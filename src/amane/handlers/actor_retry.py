"""演员站点请求失败后按理由定期重排 (fork; 写法参照影片兜底的 ``handlers/rescue_backoff.py``, 互不依赖, 合并时可并成一个调度基类).

演员某个站最近一次尝试失败 (``Actor.raw[站]._stale``: age_verification / cloudflare_challenge / timeout / rate_limited ... 的失败类原因),
缓存模式下旧快照在 ``aggregate/stale.py`` 的冷却期 (``RETRY_COOLDOWN``, 如 24 小时) 内照常复用, 冷却一过 ``retry_decision`` 给 ``retry``,
但没有任务去触发. 这里挂在定时检查上补这个洞:

- 每 ``POLL_SECONDS`` (10 分钟) 一轮; 任务队列暂停、或没有完成的演员刮削多于 ``BUSY_QUEUED`` (20) 个时这一轮不排 (存量补抓与成批离线重算排在重试之后, 不计入); 每轮最多 ``BATCH`` (20) 个 (两个数都按 ``round_scale`` 放大, 合计不超过 ``MAX_WAITING``);
- 对象: 快照带失败类 ``_stale`` 标记、冷却已过 (``retry_decision == "retry"``) 的 (演员, 站); 「查无此人 / 没有可用资料」(``not_found`` /
  ``no_usable_metadata``) 不是请求问题, 不排 (它们走每月更新);
- 从没取到过的站失败时没有快照可标: ``actor_first_fetch.py`` 在 ``actor_site_retries`` 记 0 次, 这里一并重排;
- 整站不通时只探路: 某站上一轮排的没有一位取到, 这一轮只排一位 (``probe_only_sites``), 恢复后再成批排. 否则一次封锁就把全部演员的次数用完;
- 现在发不出请求的站 (``unavailable_sites``) 不排, 也不计次数;
- 次数落库 (``actor_site_retries``); 站点后来取到了 (标记消失) 清零;
- 退避 (B4): 距上次排的时刻满 ``BACKOFF`` (1 / 6 小时) 才再排, 排过 ``MAX_RETRIES`` (3) 次还是一时的失败, 之后每 ``actor_scraping.retry_exhausted_days`` (默认 7) 天再排一次 (清单 E-15); 同一演员已有排队 / 在跑的演员刮削时不排、不计次数 (只数真正新建的);
  同一演员多个站到期时合成一条 ``only_sites=[...]``;
- 任务: ``ACTOR_SCRAPE`` 只请求点名的站 (``only_sites``), 其余站只用库里快照; 不补排整理 (``no_organize``); 优先级 ``-2`` (低于演员刮削后继的 -1).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..aggregate.stale import DEFAULT_COOLDOWN, is_failure_reason, retry_decision, stale_reason
from ..db.models import TaskStatus
from ..db.repos import RetrySites
from ..db.task_group_context import as_system_origin
from ..enums import SiteName, TaskType
from ..net.errors import BROWSER_PAUSED_DETAIL
from ..observability.models import SiteOutcomeKind
from ..sources import runtime as sources_runtime
from .actor_first_fetch import NOT_REQUEST_PROBLEMS, requeue_pairs
from .actor_image_retry import retry_missing_avatars
from .actor_site_backfill import PAGE_SITES, CrawlerSource, queue_page_backfill, sync_new_profile_sites
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from ..net.http import WebClient

logger = structlog.get_logger(__name__)

POLL_SECONDS = 600.0
BATCH = 20
BUSY_QUEUED = 20
MAX_WAITING = 150
"""没有完成的重试最多这么多个. 等待限速的任务让出工作位的名额有限 (``worker.max_parked``), 用完后会挡住别的演员任务."""
PRIORITY = -2
MAX_RETRIES = 3
"""按 ``BACKOFF`` 密排的次数; 用完后改按设置 ``actor_scraping.retry_exhausted_days``."""
BACKOFF: tuple[timedelta, ...] = (timedelta(hours=1), timedelta(hours=6))
"""第 n 次 (1 <= n < ``MAX_RETRIES``) 排过之后要等多久才排下一次."""


def probe_only_sites(
    last_round: Mapping[str, Collection[int]], failing: Collection[tuple[int, str]], busy: Collection[int]
) -> set[str]:
    """还没恢复的站: 上一轮排过的演员 (含更早排过、那时还没跑完的) 里, 跑完的没有一位取到 (都没跑完也算没恢复)."""
    return {
        site
        for site, ids in last_round.items()
        if ids and all((actor_id, site) in failing for actor_id in ids if actor_id not in busy)
    }


def limit_probes(
    due: Mapping[int, Collection[str]], probing: Collection[str], tried: Callable[[int, str], int]
) -> dict[int, list[str]]:
    """``probing`` 里的站各只留一位演员 (排过次数最少的先), 其余站照旧."""
    chosen = {
        site: min((actor_id for actor_id, sites in due.items() if site in sites), key=lambda i: (tried(i, site), i))
        for site in probing
        if any(site in sites for sites in due.values())
    }
    kept = {i: sorted(s for s in sites if chosen.get(s, i) == i) for i, sites in due.items()}
    return {i: sites for i, sites in kept.items() if sites}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def retrying_sites(hot: HotSettings) -> RetrySites:
    """按设置还会重试演员请求的站: 自动刮削开着, 且在来源列表里. 空条目清理只等这些站.

    只看长期状况 (自动刮削关着、站已移出来源列表). 请求预算用完、浏览器通道暂停、账号熔断、登录墙冷却这类临时发不出请求的站照样算:
    恢复后还会重试, 删除从严, 演员先留着."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape:
        return RetrySites()
    return RetrySites(
        profile=frozenset(str(site) for site in cfg.profile_sites),
        images=frozenset(str(site) for site in cfg.image_sites),
    )


def retry_due(retries: int, last_retry_at: datetime | None, now: datetime, exhausted: timedelta) -> bool:
    """按上次排的时刻退避: 排过 n 次后要等 ``BACKOFF[n - 1]`` (1 / 6 小时), n 达到 ``MAX_RETRIES`` 起要等 ``exhausted``; 没排过立即到期."""
    if retries <= 0 or last_retry_at is None:
        return True
    wait = exhausted if retries >= MAX_RETRIES else BACKOFF[retries - 1]
    return now >= _aware(last_retry_at) + wait


LOST_REQUEUE_MARK = "requeue:paused_or_empty_search"
"""``actor_site_backfills`` 里记「漏掉的请求已补排过」的标记 (不是站名)."""
XSLIST_EMPTY_SEARCH_FIXED_AT = datetime(2026, 12, 27, 2, 58, 19, tzinfo=UTC)
"""xslist 搜不到人的整页纯文本被当成过盾失败的问题修复的时刻; 在此之前用完的重试次数是这个问题耗掉的."""


async def requeue_lost_requests(repo: Repository, hot: HotSettings) -> int:
    """启动时补排一次旧版本漏掉、之后不会再请求的 (演员, 站), 返回排了几对 (出错只记日志, 不挡启动):

    - 最近一次结果是来源暂停 (没发请求)、没有快照、也没有重试记录的 (完整刮削当时既不记失败也不排后继);
    - xslist 在 ``XSLIST_EMPTY_SEARCH_FIXED_AT`` 之前用完重试次数、至今没有快照的."""
    cfg = hot.actor_scraping
    if not cfg.auto_scrape:
        return 0
    try:
        with failures.startup("lost_actor_requeue", "启动时漏掉的演员站点请求没能补排"):
            if LOST_REQUEUE_MARK in await repo.list_backfilled_sites():
                return 0
            enabled = {str(site) for site in cfg.profile_sites}
            noted = await repo.actor_site_retry_state()
            lost = {
                pair
                for pair, (outcome, detail) in (await repo.latest_actor_site_outcomes()).items()
                if outcome == SiteOutcomeKind.FAILED and detail == BROWSER_PAUSED_DETAIL and pair not in noted
            }
            lost |= {
                pair
                for pair, (retries, last) in noted.items()
                if pair[1] == SiteName.XSLIST and retries >= MAX_RETRIES and _aware(last) < XSLIST_EMPTY_SEARCH_FIXED_AT
            }
            pairs = await repo.never_fetched_pairs(pair for pair in lost if pair[1] in enabled)
            asked = await requeue_pairs(repo, hot, pairs=pairs, mark=LOST_REQUEUE_MARK)
    except Exception:
        logger.warning("lost actor site requeue failed", exc_info=True)
        return 0
    if asked:
        logger.info("lost actor site requests requeued", sites=dict(asked))
    return asked.total()


WORKLESS_REQUEUE_MARK = "requeue:workless_xslist"
"""``actor_site_backfills`` 里记「没有作品的演员已补排过 xslist」的标记 (不是站名)."""


async def requeue_workless_xslist(repo: Repository, hot: HotSettings) -> int:
    """启动时给没有作品、没有 xslist 快照、也没有重试记录的演员补排一次 xslist, 返回排了几位 (出错只记日志, 不挡启动).

    早先的存量补抓只排有作品的演员, 而每站只自动补一次. 有重试记录的由定时重试接着排."""
    cfg = hot.actor_scraping
    site = str(SiteName.XSLIST)
    if not cfg.auto_scrape or site not in {str(s) for s in cfg.profile_sites}:
        return 0
    try:
        with failures.startup("workless_xslist_requeue", "启动时没有作品的演员没能补排 xslist"):
            if WORKLESS_REQUEUE_MARK in await repo.list_backfilled_sites():
                return 0
            every = await repo.list_actor_ids_missing_site(site, only_with_works=False)
            with_works = set(await repo.list_actor_ids_missing_site(site))
            noted = await repo.actor_site_retry_state()
            pairs = {(i, site) for i in every if i not in with_works and (i, site) not in noted}
            asked = await requeue_pairs(repo, hot, pairs=pairs, mark=WORKLESS_REQUEUE_MARK)
    except Exception:
        logger.warning("workless actor xslist requeue failed", exc_info=True)
        return 0
    if asked:
        logger.info("workless actors queued for xslist", actors=asked.total())
    return asked.total()


def round_scale(hot: HotSettings) -> float:
    """每轮排的个数放大几倍: av_league 使用 Surfshark 节点时按整站合计上限放大, 否则每轮的个数会先成为瓶颈."""
    nodes = hot.network.surfshark
    return nodes.total_multiple if nodes.enabled and "av_league" in nodes.sites else 1.0


async def schedule_actor_retries(
    repo: Repository,
    hot: HotSettings,
    *,
    now: datetime | None = None,
    limit: int = BATCH,
    last_round: dict[str, set[int]] | None = None,
    unavailable: Collection[str] = (),
) -> int:
    """为到期的失败站点排只请求这些站的演员刮削; 返回排了几个任务.

    - 同一演员有多个站到期时合成一条 ``only_sites=[站, ...]``;
    - 按上次排的时刻退避 (``BACKOFF``), 避免每轮 (10 分钟) 都给次数 +1;
    - 同一演员已有排队中 / 在跑的演员刮削时这一轮不排、不计次数 (并入已有任务的不算新建);
    - ``last_round`` (站 → 上一轮排过的演员与更早排过还没跑完的, 调度器持有, 就地更新): 给出时整站不通的站只探一位.
    """
    if not hot.actor_scraping.auto_scrape:
        return 0
    stamp = now or datetime.now(UTC)
    state = await repo.actor_site_retry_state()
    exhausted = timedelta(days=hot.actor_scraping.retry_exhausted_days)
    due: dict[int, list[str]] = {}
    failing: set[tuple[int, str]] = set()
    for actor_id, raw in await repo.list_actors_with_stale_snapshots():
        for site, snapshot in raw.items():
            reason = stale_reason(snapshot)
            if reason is None or not is_failure_reason(reason) or reason in NOT_REQUEST_PROBLEMS:
                continue
            failing.add((actor_id, site))
            retries, last = state.get((actor_id, site), (0, None))
            if (
                site in unavailable
                or retry_decision(snapshot, stamp) != "retry"
                or not retry_due(retries, last, stamp, exhausted)
            ):
                continue
            due.setdefault(actor_id, []).append(site)
    enabled = {str(site) for site in hot.actor_scraping.profile_sites}
    for actor_id, site in sorted(await repo.never_fetched_pairs(pair for pair in state if pair not in failing)):
        failing.add((actor_id, site))
        retries, last = state[(actor_id, site)]
        rested = (
            stamp >= _aware(last) + DEFAULT_COOLDOWN if retries <= 0 else retry_due(retries, last, stamp, exhausted)
        )
        if site in enabled and site not in unavailable and rested:
            due.setdefault(actor_id, []).append(site)
    # 站点后来取到了 (有快照且不再带失败标记): 次数清零
    await repo.clear_actor_site_retries([pair for pair in state if pair not in failing])
    if not due:
        return 0
    busy = await repo.active_actor_scrape_ids()
    if last_round is not None:
        free = {actor_id: sites for actor_id, sites in due.items() if actor_id not in busy}
        due = limit_probes(
            free, probe_only_sites(last_round, failing, busy), lambda i, s: state.get((i, s), (0, None))[0]
        )
    picked = [actor_id for actor_id in sorted(due) if actor_id not in busy][:limit]
    if not picked:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [
                ActorScrapePayload(actor_id=i, only_sites=sorted(due[i]), no_organize=True, own_retry=True)
                for i in picked
            ],
            priority=PRIORITY,
        )
    await repo.mark_actor_sites_retried([(i, site) for i in picked for site in sorted(due[i])], now=stamp)
    if last_round is not None:
        for site in {site for i in picked for site in due[i]}:
            unfinished = {i for i in last_round.get(site, ()) if i in busy}
            last_round[site] = unfinished | {i for i in picked if site in due[i]}
    return len(picked)


class ActorRetryScheduler:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        worker_paused: Callable[[], bool] = lambda: False,
        *,
        poll_seconds: float = POLL_SECONDS,
        get_crawlers: Callable[[], CrawlerSource | None] = lambda: None,
        unavailable_sites: Callable[[], Collection[str]] = tuple,
        get_images: Callable[[], tuple[ResourceStore, WebClient] | None] = lambda: None,
    ) -> None:
        """``get_crawlers`` 每轮取当前的抓取器工厂: 保存设置会重建工厂, 持有旧的就看不到新填的密钥."""
        self._get_crawlers = get_crawlers
        self._unavailable_sites = unavailable_sites
        self._get_images = get_images
        self._repo = repo
        self._get_hot = get_hot
        self._worker_paused = worker_paused
        self._poll = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._pages_tried: dict[str, set[int]] = {site: set() for site in PAGE_SITES}
        """本次运行里为补存原页排过的演员, 按站."""
        self._last_round: dict[str, set[int]] = {}
        """每站上一轮排过的演员, 判断整站是否恢复; 只在内存里, 重启后第一轮照常成批排."""
        self._unrecorded_images: dict[str, tuple[int, datetime]] = {}  # (fork) 补头像失败但没留下记录的网址

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="actor-site-retry")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        await asyncio.sleep(self._poll)  # 启动后先让正常队列跑起来
        while True:
            try:
                await self.tick()
                failures.ok("actor_retry")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("actor_retry", "演员站点重试调度一直失败", exc)
                logger.warning("actor site retry tick failed", exc_info=True)
            await asyncio.sleep(self._poll)

    async def _retry_images(self) -> None:
        images, sources = self._get_images(), sources_runtime.get_store()
        if images is None or sources is None:
            return
        try:  # 补图出错不挡后面的站点重试
            with failures.watch("actor_image_retry", "演员头像补下一直失败"):
                await retry_missing_avatars(
                    self._repo,
                    *images,
                    self._get_hot(),
                    history=sources.resource_fetch_history,
                    unrecorded=self._unrecorded_images,
                )
        except Exception:
            logger.warning("actor image retry failed", exc_info=True)

    async def tick(self) -> int:
        """查一次: 队列暂停 / 正忙时不排, 否则排到期的重试; 返回排了几个.

        (fork) 顺带检查新增 / 新启用的资料站有没有对存量演员补抓过、演员页原文有没有补存完 (``actor_site_backfill``): 没有就排."""
        if self._worker_paused():
            return 0
        await self._retry_images()  # (fork) 补下没下到的头像: 不进任务队列, 队列忙也做
        scale = round_scale(self._get_hot())
        # 等待限速的任务也是 RUNNING (已让出工作位), 只计算 QUEUED 会一轮一轮越积越多
        # 存量补抓与成批离线重算一次有几千个, 计算在内时重试要等它们全部做完
        unfinished = await self._repo.count_tasks(
            [TaskStatus.QUEUED, TaskStatus.RUNNING], [TaskType.ACTOR_SCRAPE], min_priority=PRIORITY
        )
        room = MAX_WAITING - unfinished
        if unfinished > BUSY_QUEUED * scale or room <= 0:
            return 0
        try:
            with (
                failures.watch("actor_site_backfill", "新资料站的存量补抓排不上"),
                as_system_origin(),
            ):  # (fork) 新启用资料站的存量补抓是系统自己排的, 不进手动的零散任务组
                await sync_new_profile_sites(self._repo, self._get_hot(), self._get_crawlers())
                for site, tried in self._pages_tried.items():
                    if site not in self._unavailable_sites():
                        await queue_page_backfill(self._repo, self._get_hot(), site, tried=tried)
        except Exception:
            logger.warning("actor site backfill failed", exc_info=True)
        queued = await schedule_actor_retries(
            self._repo,
            self._get_hot(),
            limit=min(round(BATCH * scale), room),
            last_round=self._last_round,
            unavailable=self._unavailable_sites(),
        )
        if queued:
            logger.info("actor site retries queued", count=queued)
        return queued
