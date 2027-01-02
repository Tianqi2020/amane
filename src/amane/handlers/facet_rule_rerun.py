"""(fork, 12-21 审计 P2) 分类规则登记的自动重跑: 规则合入之后存量不会自己按新规则重判, 这里让开发版启动后自动补上 (不调模型).

与影片的自动重跑 (``handlers/rule_rerun.py``) 同一套记录 (``lineage/rule_reruns.py``) 与互斥, 区别在任务: 登记 (``lineage/rule_changes_facet.py``)
指明要重跑哪些「方案」, 每个方案是几条不调模型的任务 (``plan_tasks``).

**三类登记的先后**: 影片 (``rule_rerun.queue_rule_rerun``, 离线重算 + 采用, 全库; 只剩 ``affected_only`` 的登记时只算受影响的片, 演员同理, 见 ``rule_targets.py``) → 演员 (``subject=actor``: 每位各排一条离线演员刮削, 不联网) → 分类
(上面的方案). 前一类还在跑不排后一类: 重算采用会改系列 / 片商写法、演员重算会改名合并, 都要等它们做完再查重.

(审查第 3 轮) 用到演员重算结果的影片登记 (``RuleChange.after``) 不进第一遍影片重算, 等演员那一类记完再单独排一遍, 之后才是分类. 演员失败太多没记的,
它也留到下次启动 (不挡住分类).

**状态全在库里**: 改设置会重建 worker 连同这里的实例, 开发版每次合入都重启, 所以不留「已推迟」「在等谁」之类的内存标志. 启动时 (``queue``, worker 启动前)
与每次分组通知 (``on_groups``) 走同一个 ``_advance``: 先把已经全部做完、还没记的补记 (任务刚做完、通知还没到就重启也不会重跑), 再排下一类.
失败 / 被打断的看失败的时刻: 在程序这次启动 (``started_at``) 之前的补排一次, 之后的等下一次启动 (持续失败时不会反复排).

- **影片**: 重算任务完成、且它采用出来的刮削也都做完才记. 有别的离线重算在排队 / 运行时先等, 它结束的通知里再排.
- **演员**: 只排上次处理早于规则生效 (待跑的全是 ``affected_only`` 时不看处理时间, 只看各登记自己的条件)、有资料站快照的 (没有快照的离线重算处理不了, 不算「还没跑完」), 做完过的不再排. 已有别处排的刮削的等它做完再看.
  失败的不超过 ``_tolerance`` 位、或已经试过 ``MAX_ACTOR_ATTEMPTS`` 组的照样记已重跑, 失败的人写进分组参数 ``failed_actors``; 失败更多的不记, 下次启动只补排失败的.
  两种情况都不挡住分类.
  记之前还要等连带重核 (载荷带 ``recheck`` 的演员任务, 不论在哪个分组) 做完或失败: 后面的影片重算与查重都读她们的结果.
- **分类**: 没有方案的登记 (历史规则, 已核对) 直接记; 有方案的合成一组 (方案并集、同一方案只排一次). 有任务失败的不记, 下次启动只补排没做成的那几条.
- 库里没有影片 (新装) 时影片与分类登记直接记成已重跑; 第二层没建时不记、也不去建库.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import structlog

from ..aggregate.edition_decision import DEFAULT_TOLERANCE, EditionTolerance
from ..db.models import FacetKind, TaskStatus, TaskType
from ..lineage.rule_changes import RULE_CHANGES, RuleChange
from ..lineage.rule_reruns import mark_rerun, note_first_seen, rerun_rule_ids
from ..sources.reparse_actor import OLD_FILM_LIST_CAP
from .actor_site_backfill import BACKFILL_PRIORITY
from .models import (
    ActorScrapePayload,
    FacetDedupPayload,
    FacetNamesSyncPayload,
    GenreCanonicalizePayload,
    ScrapePayload,
    SeriesRefreshPayload,
)
from .online_check import accepted_sites, askable_sites
from .rule_rerun import pending_movie_rules, queue_rule_rerun, reparse_sites
from .rule_targets import ACTOR_ACTIONS, actor_targets, movie_targets, series_evidence_films, weak_casts

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..parsing import ContentType
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

__all__ = ["ACTOR_RERUN_SOURCE", "FACET_RERUN_SOURCE", "FacetRuleRerun", "PlannedTask", "plan_tasks"]

FACET_RERUN_SOURCE = "facet_rule_rerun"
"""分组参数 ``source`` 的取值: 认出分类重跑分组."""
ACTOR_RERUN_SOURCE = "actor_rule_rerun"
REFETCH_SOURCE = "rule_refetch"
_ARCHIVE_PREFIX = "wayback_"
"""演员登记的自动重跑分组."""
FAILED_ACTORS_PARAM = "failed_actors"
"""演员重跑分组的参数: 没重算成的演员 ``[{"id", "name"}]``."""
_UNFINISHED_PARAM = "unfinished"
"""演员重跑分组的参数: 失败的太多, 没记已重跑; 之后的分组通知不再逐人核对, 等下次启动补排."""
MAX_ACTOR_ATTEMPTS = 3

_DETERMINISTIC = (FacetKind.SERIES, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.TAG)
_BY_KEY = (FacetKind.DIRECTOR, FacetKind.ACTOR)


class PlannedTask(NamedTuple):
    type: TaskType
    payload: dict[str, object]


def plan_tasks(plan: str) -> list[PlannedTask]:
    """一个方案对应的任务; 全部不调大模型."""
    if plan == "dedup":
        return [
            *(
                PlannedTask(
                    TaskType.FACET_DEDUP,
                    FacetDedupPayload(kind=kind, deterministic_only=True).model_dump(mode="json"),
                )
                for kind in _DETERMINISTIC
            ),
            *(
                PlannedTask(
                    TaskType.FACET_DEDUP,
                    FacetDedupPayload(kind=kind, name_check=False, auto_only_key=True).model_dump(mode="json"),
                )
                for kind in _BY_KEY
            ),
        ]
    if plan == "names_sync":
        return [PlannedTask(TaskType.FACET_NAMES_SYNC, FacetNamesSyncPayload().model_dump(mode="json"))]
    if plan == "genre":
        return [
            PlannedTask(TaskType.GENRE_CANONICALIZE, GenreCanonicalizePayload(use_llm=False).model_dump(mode="json"))
        ]
    if plan == "series_reclassify":
        return [
            PlannedTask(
                TaskType.SERIES_REFRESH, SeriesRefreshPayload(reclassify=True, use_llm=False).model_dump(mode="json")
            )
        ]
    raise ValueError(f"没有这个分类重跑方案: {plan}")


def _tolerance(total: int) -> int:
    """一批里失败多少位以内算「个别失败」."""
    return max(5, total // 20)


def _task_key(task_type: TaskType, payload: object) -> tuple[TaskType, str]:
    return task_type, json.dumps(payload, ensure_ascii=False, sort_keys=True)


class _ActorStep(NamedTuple):
    blocks: bool
    """分类还要等演员."""
    group_id: int | None = None


class FacetRuleRerun:
    def __init__(
        self,
        repo: Repository,
        get_store: Callable[[], LineageStore | None],
        changes: Sequence[RuleChange] = RULE_CHANGES,
        *,
        get_sources: Callable[[], SourcesStore | None] = lambda: None,
        get_hot: Callable[[], HotSettings] | None = None,
        started_at: datetime | None = None,
    ) -> None:
        self._repo = repo
        self._get_store = get_store
        self._get_sources = get_sources
        self._get_hot = get_hot  # (fork) 排定向刮削前按路由与番号挑站
        self._all = tuple(changes)
        self._changes = tuple(c for c in changes if c.subject == "facet")
        self._actor_changes = tuple(c for c in changes if c.subject == "actor")
        self.started_at = started_at or datetime.now(UTC)
        """程序这次启动的时刻 (重建 worker 时沿用). 失败 / 被打断在它之前的可以再排一次, 之后的等下一次启动: 同一次运行里不反复重排."""
        self._finished = False
        """全部登记都记完了: 只是省掉之后每次分组通知的查询, 换了实例会重新查出同样的结论."""
        self._targets: dict[str, set[int]] = {}
        """(fork) 只算受影响的演员登记 -> 范围: 本次运行里定一次 (挑人要扫全库), 之后沿用."""
        self._waiting_fetch: frozenset[int] = frozenset()
        """(fork) 正在等谁的联网补取 (``underway`` 算没走完); 只在这批人变了时记一条日志."""

    async def queue(self) -> int | None:
        """启动时调用: 按「影片 → 演员 → 分类」的先后排还没重跑过的登记, 返回新排的演员 / 分类分组 id; 没排返回 ``None``."""
        return await self._advance()

    async def on_groups(self, group_ids: Sequence[int]) -> None:
        """分组通知: 有任务做完了, 看看能不能往下走. 判断只看库里的状态, 不看是哪一组."""
        await self._advance()

    def _retryable(self, finished_at: datetime | None) -> bool:
        return finished_at is None or finished_at < self.started_at

    async def _busy(self) -> bool:
        """``settled`` / ``underway`` 问的「还有没做完的」; 含影片登记的联网补取 (登记排上补取就记完成, 活还在做). 往下排 (``_advance``) 不看它,
        补取不挡演员、分类登记."""
        return await self._repo.recompute_busy() or await self._repo.rerun_active(
            (ACTOR_RERUN_SOURCE, FACET_RERUN_SOURCE, REFETCH_SOURCE)
        )

    async def settled(self) -> bool:
        """(fork) 登记过的重跑全部记下且没有在跑的. 只读, 不往下排 (给只需等它做完的启动任务问)."""
        store = self._get_store()
        if store is None:
            return True
        done = await rerun_rule_ids(store)
        return all(c.id in done for c in self._all) and not await self._busy()

    async def underway(self) -> bool:
        """整串重跑 (影片 → 演员 → 分类) 还没走完: 给要等它走完的钩子 (批量刮削后的查重、NFO 过期检查) 问.

        没有在跑的就先往下排一步再看: 光看「有没有在跑」, 会在两步之间的空当误以为走完了."""
        if self._get_store() is None:
            return False
        if self._finished:  # 登记全记下了, 最后排的补取可能还没做完
            return await self._repo.rerun_active((REFETCH_SOURCE,))
        if await self._busy():
            return True
        await self._advance()
        if await self._busy():
            return True
        # 只等连带重核时上面几类都没有在跑, 但还没走完
        return not self._finished and (bool(self._waiting_fetch) or await self._repo.actor_rechecks_active())

    async def _advance(self) -> int | None:
        store = self._get_store()
        if store is None or self._finished:
            return None
        done = await rerun_rule_ids(store)
        if all(c.id in done for c in self._all):
            self._finished = True
            return None
        if await self._repo.recompute_busy():
            return None
        if pending_movie_rules(done, self._all):
            done |= await self._advance_movies(store, done)
            if pending_movie_rules(done, self._all):
                return None
        if pending := [c for c in self._actor_changes if c.id not in done]:
            step = await self._advance_actors(store, pending)
            if step.blocks:
                return step.group_id
            done |= await rerun_rule_ids(store)
            if pending_movie_rules(done, self._all):  # 等演员做完的影片登记 (``RuleChange.after``): 再重算一遍
                done |= await self._advance_movies(store, done)
                if pending_movie_rules(done, self._all):
                    return None
        return await self._advance_facets(store, done)

    async def _mark(self, store: LineageStore, ids: Sequence[str], *, run_id: str, task_id: int | None = None) -> None:
        if ids and Path(store.path).exists():
            await mark_rerun(store, ids, run_id=run_id, task_id=task_id)

    async def _queue_refetch(self, ids: Collection[str]) -> bool:
        """(fork) 刚记完的影片登记里要联网补取的来源: 给相关的片 (等它名单的, 或实体发售日取自它的) 排只补这些站的刮削.
        所有登记、所有站合成一组一次建 (一部片一个任务): 同一来源的分组要做完才能建下一组, 分开建后面的会被挡掉; 一次建成中断了也不会漏站.
        只排一次: 排过的 (中断后再走到) 不重排. 返回假 = 上一组还没做完, 这次没排上: 调用方不能记登记完成."""
        pending = [
            change
            for change in self._all
            if change.id in ids and change.refetch and not await self._repo.rerun_groups(REFETCH_SOURCE, [change.id])
        ]
        if pending and await self._repo.rerun_active([REFETCH_SOURCE]):  # 反正排不上, 不必先挑片 (要扫全库)
            return False
        wanted: dict[tuple[str, ContentType, str], list[str]] = {}
        forced: dict[tuple[str, ContentType, str], list[str]] = {}  # 要强制重取的片与站 (点名站一定要问)
        named: set[tuple[str, ContentType, str]] = set()  # 只点名问、不强制重取的片
        offline: list[tuple[str, ContentType, str]] = []  # (清单 A-21) 只用快照重刮一次建待审的片
        for change in pending:
            if change.refetch_pending:
                for number, content_type, variant, missing in await self._repo.films_with_unasked_pending_costars():
                    film = (number, content_type, variant)
                    listed = [site for site in change.refetch if site in missing]
                    hot = self._get_hot() if self._get_hot is not None else None
                    asked = await askable_sites(hot, self._get_sources(), number, content_type, None, listed)
                    # (fork, Q625) 爬虫不收这个番号的站点名问也不发请求; 收不收可能看演员名, 用库里现值判
                    meta = await self._repo.get_metadata_by_number(number, variant) if hot and asked else None
                    if hot is not None and meta is not None:
                        kept = accepted_sites(hot, meta, asked)
                        asked = [site for site in asked if site in kept]
                    if asked:
                        named.add(film)
                        sites = wanted.setdefault(film, [])
                        sites.extend(site for site in asked if site not in sites)
                continue
            if change.refetch_series:  # (清单 A-21) 缺系列证据的片只问那个站; 单字母系列名的离线重刮建待审
                for number, content_type, variant, site in await series_evidence_films(self._repo):
                    film = (number, content_type, variant)
                    if site not in change.refetch:
                        offline.append(film)
                        continue
                    forced.setdefault(film, []).append(site)
                    wanted.setdefault(film, []).append(site)
                continue
            if change.refetch_unconfirmed:  # (fork)
                for number, content_type, variant, have in await self._repo.films_with_unconfirmed_costars():
                    film = (number, content_type, variant)
                    listed = [site for site in change.refetch if site not in have]
                    hot = self._get_hot() if self._get_hot is not None else None
                    if asked := await askable_sites(hot, self._get_sources(), number, content_type, None, listed):
                        named.add(film)
                        sites = wanted.setdefault(film, [])
                        sites.extend(site for site in asked if site not in sites)
                continue
            if change.refetch_weak:  # 只算一次: 片按缺口条件挑, 站全部点名
                for film in await self._films_weakly_cast():
                    sites = wanted.setdefault(film, [])
                    sites.extend(site for site in change.refetch if site not in sites)
                continue
            picked = await self._films_picked_by(change.id) if change.refetch_targeted else None  # (fork)
            for site in change.refetch:
                films = (
                    picked
                    if picked is not None
                    else await (
                        self._repo.films_dated_by(site) if change.refetch_dated else self._films_to_refetch(site)
                    )
                )
                for film in films:
                    if site not in forced.setdefault(film, []):
                        forced[film].append(site)
                    sites = wanted.setdefault(film, [])
                    if site not in sites:
                        sites.append(site)
        if not wanted and not offline:
            return True
        tasks = [
            (
                TaskType.SCRAPE,
                ScrapePayload(
                    number=number,
                    content_type=content_type,
                    variant=variant,
                    only_sites=sites,
                    # 以前答过「没有」的、库里有没写出演者的旧快照的, 都要真的再问; 按缺口挑的片照现行缺口规则请求, 两站一致就停
                    fresh_sites=forced.get((number, content_type, variant), []),
                    ask_named=(number, content_type, variant) in forced or (number, content_type, variant) in named,
                    no_organize=True,
                ).model_dump(mode="json"),
            )
            for (number, content_type, variant), sites in wanted.items()
        ]
        tasks += [
            (
                TaskType.SCRAPE,
                ScrapePayload(
                    number=number, content_type=content_type, variant=variant, offline=True, no_organize=True
                ).model_dump(mode="json"),
            )
            for number, content_type, variant in offline
        ]
        rule_ids = [change.id for change in pending]
        if await self._repo.create_rerun_group(REFETCH_SOURCE, rule_ids, tasks, priority=BACKFILL_PRIORITY) is None:
            logger.info("rule refetch deferred, previous refetch still running", rule_changes=rule_ids)
            return False
        logger.info("rule refetch queued", rule_changes=rule_ids, films=len(tasks))
        return True

    def _edition_tolerance(self) -> EditionTolerance:
        if self._get_hot is None:
            return DEFAULT_TOLERANCE
        return EditionTolerance.from_settings(self._get_hot().video_info)

    async def _films_picked_by(self, rule_id: str) -> list[tuple[str, ContentType, str]]:
        """(fork) 这条影片登记挑中的片 ``(番号, 类型, 版本)``."""
        store = self._get_store()
        assert store is not None  # 只在记登记之前走到, 那时第二层必在
        ids = await movie_targets(
            [rule_id], self._repo, store, self._get_sources(), edition_tolerance=self._edition_tolerance()
        )
        metas = await self._repo.get_metadata_by_ids(sorted(ids))
        return [(m.number, m.content_type, m.variant or "") for m in metas if m.discarded_at is None]

    async def _films_weakly_cast(self) -> list[tuple[str, ContentType, str]]:
        """(fork) 库里名单支持不足 (``costar_gate.weakly_supported``)、还没有完整演员表来源快照的片 ``(番号, 类型, 版本)``.
        只有一个独立来源组的片原来的缺口规则就管, 不在其内."""
        return [
            (meta.number, meta.content_type, meta.variant or "") async for meta in weak_casts(self._repo, asked=False)
        ]

    async def _films_to_refetch(self, site: str) -> list[tuple[str, ContentType, str]]:
        """(fork) 一个补取来源要重问的片 ``(番号, 类型, 版本)``: 存档站是取到过网页却记成没有的, 其余是等它出演名单的."""
        if not site.startswith(_ARCHIVE_PREFIX):
            return await self._repo.films_waiting_for_cast_list(site)
        sources = self._get_sources()
        if sources is None:
            raise RuntimeError("来源库未就绪, 补取留到下次")  # 抛出 = 登记不记完成
        found = {}
        for metadata_id, number in await sources.missed_with_pages(site):
            meta = (
                await self._repo.get_metadata(metadata_id)
                if metadata_id is not None
                else await self._repo.get_metadata_by_number(number)
            )
            if meta is not None and meta.id is not None and meta.discarded_at is None:
                found[meta.id] = (meta.number, meta.content_type, meta.variant or "")
        return list(found.values())

    async def _advance_movies(self, store: LineageStore, done: set[str]) -> set[str]:
        """记下已经重算并采用完的影片登记; 还有剩的就排重算. 返回这次记下的. 调用时没有离线重算与采用在跑."""
        recomputes = await self._repo.rule_recomputes()
        marked: set[str] = set()
        for recompute in recomputes:
            if recompute.status is not TaskStatus.DONE:
                continue
            ids = [i for i in pending_movie_rules(done | marked, self._all) if i in recompute.rule_ids]
            if ids:
                if not await self._queue_refetch(ids):  # 先排补取再记完成: 两步之间中断, 下次还走得到这里
                    return marked  # 没排上: 这些登记留着, 上一组做完的分组通知会再走到这里
                await self._mark(store, ids, run_id=recompute.run_id, task_id=recompute.task_id)
                marked |= set(ids)
                logger.info("rule rerun finished", source="rule_rerun", rule_changes=ids, task_id=recompute.task_id)
        left = set(pending_movie_rules(done | marked, self._all))
        if not left:
            return marked
        latest = next((r for r in recomputes if r.rule_ids & left), None)
        if (latest is None or self._retryable(latest.finished_at)) and await queue_rule_rerun(
            self._repo,
            store,
            self._all,
            sources=self._get_sources(),
            edition_tolerance=self._edition_tolerance(),
        ) is None:
            return marked if await self._repo.has_live_metadata() else marked | left  # 库里没有影片: 没有可重算的
        return marked

    async def _advance_actors(self, store: LineageStore, pending: Sequence[RuleChange]) -> _ActorStep:
        previous, self._waiting_fetch = self._waiting_fetch, frozenset()
        if await self._repo.rerun_active([ACTOR_RERUN_SOURCE]):
            return _ActorStep(blocks=True)
        ids = [c.id for c in pending]
        for rule_id in ids:  # (fork) 先放回旧口径误清的演员一类的动作, 放回的人这一轮就在别的登记的范围里
            if action := ACTOR_ACTIONS.get(rule_id):
                await action(self._repo)
        groups = await self._repo.rerun_groups(ACTOR_RERUN_SOURCE, ids)
        retry = bool(groups) and not await self._repo.group_finished_since(groups[0][0], self.started_at)
        if groups and not retry and groups[0][1].get(_UNFINISHED_PARAM):
            return _ActorStep(blocks=False)
        outcomes = await self._repo.actor_rerun_outcomes([group_id for group_id, _ in groups])
        # 旧版在生效时刻之后、换上新版之前处理过的也算没按新规则算过
        seen = await note_first_seen(store, ids, self.started_at)
        # (fork) 要补取的人按快照缺什么挑, 别处刚刮过 (没问到那个站) 也算: 补完快照自然不在范围里
        refetching: set[int] = set()
        for change in pending:
            if change.affected_only and change.refetch:
                refetching |= await self._targets_of(change.id)
        if all(c.affected_only for c in pending):
            # 范围只由登记自己的条件定: 装上新版后刚被别的任务碰过 (比如只补一个站) 不等于按这条规则算过; 做完的由下面的 DONE 排除
            everyone = sorted(await self._repo.all_actor_ids())
            picked: set[int] = set()
            for rule_id in ids:
                picked |= await self._targets_of(rule_id)
            stale = [i for i in everyone if i in picked or i in outcomes]  # 排过的留着: 失败前已重新解析的也要重试
        else:
            stale = await self._repo.stale_actor_ids(max(max(c.effective_at, seen[c.id]) for c in pending))
            stale = sorted({*stale, *refetching})
        left = [i for i in stale if outcomes.get(i) is not TaskStatus.DONE]
        failed = [i for i in left if i in outcomes]
        untried = [i for i in left if i not in outcomes]
        if untried:
            elsewhere = await self._repo.active_actor_ids()
            # (fork) 要补取的即使别处排着也提交 (那条未必问这个站): 全被复用时这次不建组, 那条做完后的通知再提交
            free = [i for i in untried if i not in elsewhere or i in refetching]
            if ready := await self._repo.actors_with_snapshots(free):
                return await self._queue_or_wait(ids, ready, previous)
            if busy := await self._repo.actors_with_snapshots([i for i in untried if i in elsewhere]):
                self._wait_for(ids, busy, previous)
                return _ActorStep(blocks=True)  # 在别处排着: 入队层会复用那条, 等它做完再看
        few = len(failed) <= _tolerance(len(outcomes)) or len(groups) >= MAX_ACTOR_ATTEMPTS
        if failed and not few and retry:
            return await self._queue_or_wait(ids, failed, previous)
        if await self._repo.actor_rechecks_active():
            # 她们的重算牵连到的人 (``db/actor_recheck.py``) 还没重核完, 可能在别的分组里: 做完 / 失败 / 取消都会有分组通知, 那时再来
            return _ActorStep(blocks=True)
        # (fork) 没存原文的补取是另排的联网刮削: 等它做完 / 失败, 之后的影片重算要读取回来的页
        if (sites := {site for c in pending for site in c.refetch}) and (
            waiting := (set(outcomes) | refetching) & await self._repo.actor_ids_fetching(sites)
        ):
            self._wait_for(ids, waiting, previous)
            return _ActorStep(blocks=True)
        if groups:
            await self._note_failures(groups[0][0], outcomes, unfinished=bool(failed) and not few)
        if failed and not few:
            return _ActorStep(blocks=False)
        await self._mark(store, ids, run_id=f"group:{groups[0][0]}" if groups else "")
        logger.info(
            "rule rerun finished",
            source=ACTOR_RERUN_SOURCE,
            rule_changes=ids,
            actors=len(outcomes),
            refetch_missing=await self._refetch_missing(pending, outcomes),
        )
        return _ActorStep(blocks=False)

    def _wait_for(self, rule_ids: Sequence[str], actor_ids: Collection[int], previous: frozenset[int]) -> None:
        """(fork) 记下正在等谁的别处刮削 (``underway`` 算没走完); 人变了记一条日志."""
        self._waiting_fetch = frozenset(actor_ids)
        if self._waiting_fetch != previous:
            logger.info("actor rule rerun waiting", rule_changes=rule_ids, actors=len(self._waiting_fetch))

    async def _queue_or_wait(
        self, rule_ids: Sequence[str], actor_ids: Sequence[int], previous: frozenset[int]
    ) -> _ActorStep:
        step = await self._queue_actors(rule_ids, actor_ids)
        if step.group_id is None:  # 全部复用了别处已排的
            self._wait_for(rule_ids, actor_ids, previous)
        return step

    async def _refetch_missing(self, pending: Sequence[RuleChange], actor_ids: Collection[int]) -> int:
        """(fork) 登记要补取、做完时仍在范围里 (没取回来) 的人数."""
        missing: set[int] = set()
        for change in pending:
            if change.affected_only and change.refetch:
                candidates = sorted({*actor_ids, *await self._targets_of(change.id)})
                missing |= set(await actor_targets([change.id], self._repo, candidates))  # 现查, 不用缓存
        return len(missing)

    async def _targets_of(self, rule_id: str) -> set[int]:
        if rule_id not in self._targets:
            everyone = sorted(await self._repo.all_actor_ids())
            self._targets[rule_id] = set(await actor_targets([rule_id], self._repo, everyone))
        return self._targets[rule_id]

    async def _queue_actors(self, rule_ids: Sequence[str], actor_ids: Sequence[int]) -> _ActorStep:
        sites = reparse_sites(rule_ids, self._actor_changes)  # (fork) 解析改了的站
        applied = [c for c in self._actor_changes if c.id in rule_ids]
        refetch = [site for c in applied if not c.affected_only for site in c.refetch]  # (fork) 默认空
        targeted: dict[int, list[str]] = {}  # (fork) 只算受影响的登记, 只给它挑中的人补取
        absent: dict[
            int, list[str]
        ] = {}  # (fork, Q529) 登记要补取、自己又不重新解析的站: 挑中的人还没有快照就联网取一次
        for change in (c for c in applied if c.affected_only and c.refetch):
            for actor_id in sorted(await self._targets_of(change.id) & set(actor_ids)):
                targeted.setdefault(actor_id, []).extend(change.refetch)
                absent.setdefault(actor_id, []).extend(s for s in change.refetch if s not in change.reparse)
        capped = [site for c in self._actor_changes if c.id in rule_ids for site in c.refetch_truncated]  # (fork)
        truncated = await self._repo.actors_with_truncated_films(actor_ids, capped, OLD_FILM_LIST_CAP)
        tasks = [
            (
                TaskType.ACTOR_SCRAPE,
                ActorScrapePayload(
                    actor_id=i,
                    offline=True,
                    no_organize=True,
                    reparse_sites=sites,
                    refetch_sites=[
                        *dict.fromkeys([*refetch, *targeted.get(i, []), *truncated.get(i, [])])
                    ],  # (fork) 没存原文才联网补抓
                    fetch_absent_sites=[*dict.fromkeys(absent.get(i, []))],
                ).model_dump(mode="json"),
            )
            for i in actor_ids
        ]
        group_id = await self._repo.create_rerun_group(ACTOR_RERUN_SOURCE, rule_ids, tasks, priority=BACKFILL_PRIORITY)
        if group_id:  # 全部复用了别处已排的 (``RERUN_ALREADY_QUEUED``): 没有新组, 同样等它们做完
            logger.info("actor rule rerun queued", group_id=group_id, rule_changes=rule_ids, actors=len(tasks))
        return _ActorStep(blocks=True, group_id=group_id or None)

    async def _note_failures(self, group_id: int, outcomes: dict[int, TaskStatus], *, unfinished: bool) -> None:
        """没重算成的演员写进分组参数并记一条警告: 记不记已重跑都让人看得见是谁."""
        failed = sorted(i for i, status in outcomes.items() if status is TaskStatus.FAILED)
        if not failed:
            return
        names = await self._repo.get_actor_names(failed)
        people = [{"id": i, "name": names.get(i, "")} for i in failed]
        await self._repo.update_group_params(group_id, {FAILED_ACTORS_PARAM: people, _UNFINISHED_PARAM: unfinished})
        logger.warning("actor rule rerun left failures", group_id=group_id, failed=people, unfinished=unfinished)

    async def _advance_facets(self, store: LineageStore, done: set[str]) -> int | None:
        await self._mark(store, [c.id for c in self._changes if not c.plans and c.id not in done], run_id="verified")
        pending = [c for c in self._changes if c.plans and c.id not in done]
        if not pending or await self._repo.rerun_active([FACET_RERUN_SOURCE]):
            return None
        if not await self._repo.has_live_metadata():
            await self._mark(store, [c.id for c in pending], run_id="")
            return None
        rows = await self._repo.rerun_tasks(FACET_RERUN_SOURCE)
        missing: dict[tuple[TaskType, str], PlannedTask] = {}
        waiting: list[str] = []
        for change in pending:
            groups = {group_id for group_id, _ in await self._repo.rerun_groups(FACET_RERUN_SOURCE, [change.id])}
            tried = {_task_key(r.type, r.payload): r.finished_at for r in rows if r.group_id in groups}
            finished = {
                _task_key(r.type, r.payload) for r in rows if r.group_id in groups and r.status is TaskStatus.DONE
            }
            planned = {_task_key(t.type, t.payload): t for plan in change.plans for t in plan_tasks(plan)}
            left = {key: task for key, task in planned.items() if key not in finished}
            if not left:
                await self._mark(store, [change.id], run_id=f"group:{max(groups)}" if groups else "")
                logger.info("rule rerun finished", source=FACET_RERUN_SOURCE, rule_changes=[change.id])
                continue
            queueable = {key: task for key, task in left.items() if key not in tried or self._retryable(tried[key])}
            if queueable:
                waiting.append(change.id)
                missing |= queueable
        if not missing:
            return None
        group_id = await self._repo.create_rerun_group(FACET_RERUN_SOURCE, waiting, list(missing.values()))
        if group_id:
            logger.info("facet rule rerun queued", group_id=group_id, rule_changes=waiting, tasks=len(missing))
        return group_id or None
