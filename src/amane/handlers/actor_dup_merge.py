"""ACTOR_DUP_MERGE (台账 Q185): 演员库里同一个人的两条实体, 按资料站 id 核对.

判定在 ``aggregate/actor_dup.py`` (强证据 = 至少两个独立站点组的 id 一致、其中有 minnano / javdb / theporndb 之一、无矛盾, 并且至少有 1 条交叉署名佐证
(影片站把一方名下的影片署成了另一方的名字, 取自来源库 ``snapshots`` 的最新快照); 其余是弱证据, 只记待审).
记录用现有的重名查重审核行 (``facet_dedup_reviews``, ``source=site_id``): 强证据合并后记一条 ``auto_merged`` (审核页可撤销),
弱证据记一条 ``pending`` (审核页人工确认或驳回; 驳回 / 撤销过的名字集合之后不再提). 合并走现有的演员合并路径
(``Repository.merge_facet_group`` -> ``merge_link_facets``): 保留双方别名、影片关联改指主实体、人物字段填空、源标签与收藏并入.
合并前双方的整行与被并方级联删除的关联行存进审核行 (``MergeRecord.actor_archive``), 审核页撤销时据此还原; 合并成功后被并掉的一方整行另存
``raw_archive`` (``merge_discarded``); 同站内容不同的快照由合并路径自己存档.

可手动提交; 批量刮削全部结束后也会自动排一次 (``dry_run=False``, 见 ``scheduler/post_batch_dedup.py``), 不挂定时. 预演 (``dry_run``) 不写库、不存档、不排任何任务.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, cast

import structlog

from ..aggregate.actor_dup import (
    NO_CREDIT_STORE_REASON,
    NO_CROSS_CREDIT_REASON,
    ActorDupInput,
    DupGroup,
    FilmCredits,
    Verdict,
    WeakKind,
    judge_actor_duplicates,
)
from ..aggregate.actor_merge import is_capped_javlibrary
from ..db.models import FacetDedupSource, FacetDedupStatus, FacetKind
from ..db.raw_archive import REASON_MERGE_DISCARDED, ArchiveWriteError, archive_snapshot
from ..db.repo_types import FacetGroupDraft, MergeRecord
from ..db.repos.declined_split import split_declined
from ..db.repos.tasks import ACTOR_FOLLOWUP_PRIORITY
from ..enums import ActorGender, TaskType
from ..observability.recorder import get_task_id
from ..sources import runtime as sources_runtime
from ..sources.safeopen import DatabaseUnavailable
from ..sources.store import StoreClosedError
from .actor_dup_refine import (
    Refined,
    RefinedAction,
    conflicting_merges,
    demote,
    kept_by_votes,
    refine_group,
    weak_of,
)
from .actor_stage_name import StageNameUpdater
from .models import ActorDupGroupItem, ActorDupMember, ActorDupMergePayload, ActorDupMergeResult, ActorScrapePayload
from .nfo_follow import follow_nfo
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

__all__ = ["ActorDupMergeHandler"]

_RESULT_GROUP_LIMIT = 500
"""任务结果里最多带多少组明细 (计数照实统计)."""


@dataclass
class _Plan:
    group: DupGroup
    names: list[str]
    refined: Refined | None
    action: RefinedAction
    user_declined: bool = False


class ActorDupMergeHandler(TaskHandler[ActorDupMergePayload, ActorDupMergeResult]):
    def __init__(self, repo: Repository, hot: HotSettings, sources: SourcesStore | None = None) -> None:
        super().__init__(payload_t=ActorDupMergePayload, result_t=ActorDupMergeResult)
        self._repo = repo
        self._hot = hot
        self._sources = sources

    async def _load_credits(self, inputs: Sequence[ActorDupInput]) -> FilmCredits | None:
        """候选实体 (第一遍不带署名判出的所有组的成员, 含弱组: 弱组的交叉署名只用来列在依据里给人看) 名下影片的各站署名; 来源库不可用返回 ``None``.

        名单已整理: 去掉男优; javlibrary 名单恰为展示上限 (可能被截断) 的站记进 ``capped``, 本身不产生交叉署名, 但照样参与合演排除与锚.
        """
        # 第一遍不带署名判, 只为找出候选. (fork) 判定是纯计算, 放到线程里不占事件循环
        first = await asyncio.to_thread(judge_actor_duplicates, inputs)
        candidates = {m for g in first for m in g.members}
        film_ids = {f for a in inputs if a.id in candidates for f in a.films}
        if not film_ids:
            return FilmCredits()  # 没有任何候选, 用不着来源库
        numbers = await self._repo.get_metadata_numbers(film_ids)
        store = self._sources or sources_runtime.get_store()
        if store is None:
            logger.warning("actor dup merge: sources store unavailable, cross credits not checked")
            return None
        try:
            raw = await store.movie_actor_credits(numbers)
        except (DatabaseUnavailable, StoreClosedError, sqlite3.OperationalError) as exc:
            logger.warning("actor dup merge: sources db unavailable, cross credits not checked", error=str(exc))
            return None
        sites: dict[int, dict[str, tuple[str, ...]]] = {}
        capped: dict[int, set[str]] = {}
        for film, by_site in raw.items():
            for site, credited in by_site.items():
                if is_capped_javlibrary(site, credited):
                    capped.setdefault(film, set()).add(site)
                names = tuple(n for n, gender in credited if gender != ActorGender.MALE)
                if names:
                    sites.setdefault(film, {})[site] = names
        return FilmCredits(numbers=numbers, sites=sites, capped={f: frozenset(v) for f, v in capped.items()})

    async def handle(self, payload: ActorDupMergePayload) -> TaskResult[ActorDupMergeResult]:
        inputs = await self._repo.list_actor_dup_inputs()
        by_id = {a.id: a for a in inputs}
        credits = await self._load_credits(inputs)
        if credits is None and not payload.dry_run:
            return TaskResult(
                success=False, error="来源库不可用, 无法核对交叉署名; 不合并也不写待审 (预演仍可看), 来源库恢复后重跑"
            )
        groups = await asyncio.to_thread(  # (fork) 同上
            judge_actor_duplicates,
            inputs,
            credits or FilmCredits(),
            single_source_min=self._hot.facet_dedup.actor_single_source_min,
        )
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR)
        result = ActorDupMergeResult(
            dry_run=payload.dry_run, actors_checked=len(inputs), credits_checked=credits is not None
        )
        total = len(groups)
        updater = StageNameUpdater(self._repo, self._hot)
        plans: list[_Plan] = []
        for index, group in enumerate(groups):
            await self.report_progress(index, total, "actor_dup_merge")
            names = [by_id[m].name for m in group.members]
            if any(frozenset(names) <= known for known in declined):  # 整组都在用户驳回过的集合里
                plans.append(_Plan(group, names, None, RefinedAction.PENDING, user_declined=True))
                continue
            refined = await refine_group(group, by_id, updater)
            group = demote(refined.group, by_id, declined)
            action = refined.action
            if action is RefinedAction.MERGE and group.verdict is not Verdict.STRONG:
                action = RefinedAction.PENDING  # 合并前被降级 (锁定字段 / 用户亲手定名 / 驳回过)
            plans.append(_Plan(group, names, refined, action))
        # 同一个演员出现在 >=2 个要合并的组里: 各组之间两两再核硬反证, 任一对冲突整个连通块都转待审
        merging = {i: p.group.members for i, p in enumerate(plans) if p.action is RefinedAction.MERGE}
        for i, why in (await conflicting_merges(merging, by_id, updater)).items():
            plan = plans[i]
            plan.group = weak_of(plan.group, [why])
            plan.action = RefinedAction.PENDING
        if not payload.dry_run:
            await self._look_up_alias_pairs(plans, by_id)  # (fork, Q562)
        for plan in plans:
            group, names, refined = plan.group, plan.names, plan.refined
            if plan.user_declined or refined is None:
                item = self._item(group, by_id, "none")
                item.outcome = None if payload.dry_run else "declined"
                result.declined += 0 if payload.dry_run else 1
                result.weak += 1 if group.verdict is Verdict.WEAK else 0
                result.strong += 1 if group.verdict is Verdict.STRONG else 0
                if len(result.groups) < _RESULT_GROUP_LIMIT:
                    result.groups.append(item)
                continue
            action = plan.action
            if action is RefinedAction.PENDING and group.verdict is Verdict.WEAK:
                group.weak_reasons = list(dict.fromkeys([*group.weak_reasons, *refined.reasons]))
            if credits is None:  # 预演: 降级原因是「没核」, 不是「核过没有」
                group.weak_reasons = [
                    NO_CREDIT_STORE_REASON if r == NO_CROSS_CREDIT_REASON else r for r in group.weak_reasons
                ]
            if action in (RefinedAction.DECLINE, RefinedAction.WITHDRAW):
                result.auto_declined += action is RefinedAction.DECLINE
                result.withdrawn += action is RefinedAction.WITHDRAW
            if group.verdict is Verdict.STRONG:
                result.strong += 1
            else:
                result.weak += 1
            item = self._item(group, by_id, action.value)
            if action in (RefinedAction.DECLINE, RefinedAction.WITHDRAW):
                item.reasons = refined.reasons
            if not payload.dry_run:
                await self._execute(group, by_id, names, item, result, refined, declined, sync_nfo=payload.sync_nfo)
            if len(result.groups) < _RESULT_GROUP_LIMIT:
                result.groups.append(item)
        await self.report_progress(total, total, "actor_dup_merge")
        relinked = (
            0 if payload.dry_run else await self._repo.relink_unlinked_actor_films()
        )  # 存量: 名字现已能解析到演员的影片补挂 (Q185)
        logger.info(
            "actor dup merge done",
            relinked_films=relinked,
            dry_run=payload.dry_run,
            strong=result.strong,
            weak=result.weak,
            merged_actors=result.merged_actors,
            pending_added=result.pending_added,
        )
        return TaskResult(success=True, result=result)

    async def _look_up_alias_pairs(self, plans: Sequence[_Plan], by_id: Mapping[int, ActorDupInput]) -> None:
        """(fork, Q562, 用户 12-31「应该去查更多的信息」) 只靠别名对上、没有共同作品、要进待审的一对: 两人里资料过期 / 没查过的排一次
        演员资料刮削 (各站资料页、作品表、生日、头像), 待审里写明; 查完由下一次核对 / 重审重判, 仍定不下才留待审."""
        if not self._hot.actor_scraping.auto_scrape:
            return
        stale_before = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            days=self._hot.actor_scraping.cache_max_age_days
        )
        wanted: dict[int, _Plan] = {}
        for plan in plans:
            if plan.action is not RefinedAction.PENDING or plan.group.weak_kind is not WeakKind.ALIAS_ONLY:
                continue
            first, second = (by_id[m] for m in plan.group.members)
            if first.films & second.films:
                continue
            for member in plan.group.members:
                actor = await self._repo.get_actor(member)
                seen = actor.last_scraped_at if actor is not None else None
                if actor is not None and (seen is None or seen.replace(tzinfo=None) < stale_before):
                    wanted[member] = plan
        if not wanted:
            return
        await self._repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, no_organize=True) for i in wanted],  # 已在排队的由入队合并
            priority=ACTOR_FOLLOWUP_PRIORITY,
        )
        for plan in {id(p): p for p in wanted.values()}.values():
            plan.group.weak_reasons = [*plan.group.weak_reasons, "已排补查 (演员资料刮削), 查完重判"]

    @staticmethod
    def _item(group: DupGroup, by_id: Mapping[int, ActorDupInput], action: str) -> ActorDupGroupItem:
        def member(i: int) -> ActorDupMember:
            return ActorDupMember(id=i, name=by_id[i].name, films=len(by_id[i].films))

        strong = group.verdict is Verdict.STRONG
        return ActorDupGroupItem(
            verdict="strong" if strong else "weak",
            action=cast("Literal['merge', 'pending', 'decline', 'withdraw', 'none']", action),
            primary=member(group.primary),
            sources=[member(i) for i in group.sources],
            evidence=list(group.evidence),
            reasons=list(group.weak_reasons),
        )

    @staticmethod
    def _draft(group: DupGroup, by_id: Mapping[int, ActorDupInput], names: list[str]) -> FacetGroupDraft:
        primary = by_id[group.primary]
        if group.verdict is Verdict.STRONG:
            basis = group.basis or (
                f"独立站点组 {', '.join(group.agree_groups)} 一致, 无矛盾, "
                + ("一方在库里没有作品, 交叉署名无从佐证 (已核性别与名单分列)" if group.waived else "有交叉署名佐证")
            )
            why = (
                f"站点 id 核对 (Q185): 强证据 ({basis}); "
                f"主实体 {primary.name} (id {primary.id}, 影片数多者, 打平取 id 小者). "
            )
        else:
            why = f"站点 id 核对 (Q185): 弱证据, 待人工确认 ({'; '.join(group.weak_reasons)}). "
        reason = why + "依据: " + "; ".join(group.evidence)
        return FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=names,
            suggested_canonical=primary.name,
            reason=reason,
            source=FacetDedupSource.SITE_ID,
        )

    async def _settle(
        self,
        refined: Refined,
        draft: FacetGroupDraft,
        names: list[str],
        item: ActorDupGroupItem,
        result: ActorDupMergeResult,
    ) -> None:
        """记为「不是同一人」(已有同组待审行就改记它, 没有就先记一条再改) 或撤回已有待审行; 都写重审日志, 可在日志页撤销."""
        from ..db.repos.facet_dedup_reviews import pending_evidence
        from ..reviews.rejudge.facet_dedup import FacetDedupRejudger  # 惰性导入: 重审模块反过来依赖本包
        from ..reviews.rejudge.protocol import RejudgeContext, RejudgeOutcome, RejudgeVerdict

        decline = refined.action is RefinedAction.DECLINE
        if await kept_by_votes(refined, names, self._repo, StageNameUpdater(self._repo, self._hot)):  # (fork)
            item.outcome = "nothing"
            return
        row = await self._repo.find_pending_facet_dedup(FacetKind.ACTOR, names)
        if row is None and decline:
            row = await self._repo.add_pending_facet_dedup(draft)
        if row is None or row.id is None:
            if decline and len(await self._repo.get_actors_by_names(names)) < len(names):
                item.outcome = "stale"
                result.stale += 1
            else:
                item.outcome = "nothing"
            return
        if not decline and len(pending_evidence(row)) > 1:  # (审查第 3 轮) 行上还有别的来源的证据: 不撤
            item.outcome = "nothing"
            return
        rejudger = FacetDedupRejudger(self._repo, self._hot)
        reason = "; ".join(refined.reasons) or ("明确不是同一人" if decline else "不构成候选")
        verdict = RejudgeVerdict(
            row_id=row.id,
            outcome=RejudgeOutcome.AUTO if decline else RejudgeOutcome.WITHDRAW,
            subject=f"actor: {' / '.join(names)}",
            reason=reason,
            detail={"source": FacetDedupSource.SITE_ID.value, "decline": decline, "names": names},
            snapshot=rejudger.row_snapshot(row),
        )
        applied = await rejudger.apply(verdict, RejudgeContext(self._repo, self._hot, task_id=get_task_id()))
        if applied.applied:
            item.outcome = "auto_declined" if decline else "withdrawn"
        else:
            item.outcome = "stale"
            result.stale += 1

    async def _execute(
        self,
        group: DupGroup,
        by_id: Mapping[int, ActorDupInput],
        names: list[str],
        item: ActorDupGroupItem,
        result: ActorDupMergeResult,
        refined: Refined,
        declined: Sequence[frozenset[str]],
        *,
        sync_nfo: bool,
    ) -> None:
        draft = self._draft(group, by_id, names)
        if refined.action in (RefinedAction.DECLINE, RefinedAction.WITHDRAW):
            await self._settle(refined, draft, names, item, result)
            return
        if group.verdict is not Verdict.STRONG:
            # 组里有驳回过的一对就拆开, 只提有直接依据、又没定过的部分
            linked = {frozenset((by_id[p].name, by_id[q].name)) for p, q in group.links}
            parts = split_declined(draft, declined, linked=linked or None)
            added = [row for part in parts if (row := await self._repo.add_pending_facet_dedup(part)) is not None]
            if not parts:
                item.outcome = "declined"
                result.declined += 1
            elif added:
                item.outcome = "pending_added"
                result.pending_added += len(added)
            elif len(await self._repo.get_actors_by_names(names)) < len(names):
                item.outcome = "stale"  # 名字已对不上现状 (被别处合并 / 改名)
                result.stale += 1
            else:
                item.outcome = "pending_exists"
            return
        primary = by_id[group.primary]
        merged = await self._repo.merge_facet_group(
            FacetKind.ACTOR, names, primary.name, review=(draft, FacetDedupStatus.AUTO_MERGED), archive_actors=True
        )
        if merged is None:
            item.outcome = "stale"
            result.stale += 1
            return
        # 合并成功后才存档被并掉的一方 (取自审核行里的存档, 名字对不上作废时不留「已并掉」的记录).
        record = MergeRecord.model_validate(merged.review.affected)
        for entry in record.actor_archive.sources if record.actor_archive else []:
            try:
                archive_snapshot(
                    kind="actor",
                    subject_id=entry.row.get("id"),
                    subject=str(entry.row.get("name")),
                    site="actor_row",
                    reason=REASON_MERGE_DISCARDED,
                    payload={**entry.row, "aliases": entry.aliases},
                    task_id=get_task_id(),
                    extra={"target_id": primary.id, "target_name": primary.name, "by": "actor_dup_merge"},
                )
            except ArchiveWriteError as exc:  # (fork) 合并已提交, 被并掉的一方在审核行里还有存档
                logger.error("merged actor not archived", actor_id=entry.row.get("id"), error=str(exc))
        item.outcome = "merged"
        result.merged_groups += 1
        result.merged_actors += len(group.sources)
        if await follow_nfo(self._repo, merged.change, sync_nfo=sync_nfo, enabled=self._hot.facet_dedup.sync_nfo):
            result.nfo_sync_tasks += 1
