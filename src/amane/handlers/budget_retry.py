"""请求预算用完 / 过盾暂时过不去而被跳过的站, 条件恢复后自动补抓 (fork 自有).

过盾失败 (``cloudflare_challenge`` / ``browser_paused`` / ``corner_*``) 同理: 这类任务本身照常结束 (不占工作位等人), 缺口留在补抓清单里;
浏览器通道不再暂停后 (用户在角落小窗点过了、暂停到期) 才排补抓, 不会一批全部烧掉; 暂停期间每小时在日志里提示一次「需要去角落小窗点一下」.
兜底站的失败行 (缺口 ``source == "rescue"``) 不在这里排, 交给 ``rescue_backoff`` (两边都排会各记各的次数、重复补抓); 路由里的按需站过盾失败
会同时留下缺口和失败行, 同片同站有 ``rescue_backoff`` 还会接着排的失败行 (有下次自动重试时刻) 时这里也不排; 提示里的 held 仍把它们算上.

站点设置里的 ``hourly_limit`` / ``daily_limit`` 用完后, 该站这次刮削被「跳过」(不算失败也不熔断); 第二层记下逐站结论 ``skipped`` /
``budget_exhausted`` (``lineage/site_gaps.py`` 里叫 ``circuit_skipped`` 缺口). 只靠人去「补抓」清单里点, 预算一恢复就没人接着做. 这里挂在定时检查上:

- 只看有预算上限的站, 该站现在预算有余量 (没有被总闸挡住) 才排; 一轮排的片数不超过 ``剩余额度 // REQUESTS_PER_FILM`` (留一点余量),
  也不超过 ``BATCH``, 余下的下一轮接着排, 所以不会一下子又把预算用光;
- 只补抓这个站 (``only_sites``, ``fresh_sites``): 别的站只读库里的快照, 不重刮; 一律不整理, 低优先级 (``-2``);
- 多站刮削里只是某个站预算用完的, 整部片照旧用别的站完成 (跳过的站记进缺口), 这里再补这一个站;
  整个刮削只限定了这一个站 (``only_sites``) 又被跳过的任务也一样走这条路, 任务本身照常结束, 不占着工作位等预算;
- 已经排过、还没补上的片 ``REQUEUE_AFTER`` 内不重复排; 按「站 + 番号」把次数与下次最早时间存库 (``budget_retry_attempts``, 重启不丢),
  同一番号最多自动补 ``scraping.budget_retry_max_attempts`` 次 (超过留日志, 不再自动补; ``ATTEMPT_RESET_AFTER`` 之后重新计); 队列里已有会问到这个站的同号刮削任务 (排队或在跑) 也不再排;
- 登录熔断 / 账号被停用的站由别的机制管 (清单里的 ``circuit_skipped`` 依据只取 ``budget_exhausted``), 队列暂停或排队的刮削很多时这一轮不排.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskStatus
from ..db.task_group_context import as_system_origin
from ..enums import TaskType
from ..lineage.site_gaps import list_site_gaps
from ..parsing import ContentType
from .models import ScrapePayload
from .rescue_failures import scrape_numbers_in_queue, site_queued

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..net.site_session import SessionStore, SiteSession

logger = structlog.get_logger(__name__)

POLL_SECONDS = 300.0
BATCH = 20
"""每轮每站最多排多少部."""
BUSY_QUEUED = 20
"""队列里排队的刮削任务多于这个数时这一轮不排."""
REQUESTS_PER_FILM = 8
"""估计每部片补一个站要用多少次请求 (JavLibrary 实测约 6 次, 留余量); 决定一轮能排几部."""
RESERVE_FRACTION = 0.2
"""预算剩余不足上限的这个比例时不排 (留给正常刮削)."""
REQUEUE_AFTER = 2 * 3600.0
ATTEMPT_RESET_AFTER = timedelta(days=7)
"""最近一次排补抓已过这么久, 次数重新计 (之后又出现的新缺口不受很久以前那几次的牵连)."""
DEFAULT_MAX_ATTEMPTS = 5
PRIORITY = -2
SKIP_BASE = "budget_exhausted"
CHALLENGE_REASONS = frozenset({"cloudflare_challenge", "browser_paused", "corner_timeout", "corner_cooldown"})
"""「过盾要人点、暂时过不去」类失败原因 (缺口的 ``reason``)."""
NOTICE_EVERY = 3600.0


def room(used: tuple[int, int], hourly: int | None, daily: int | None) -> int:
    """现在还能发多少次请求 (按小时与天里更紧的那个, 扣掉留给正常刮削的余量); 没有上限返回 -1 (不限, 这条路不管)."""
    left: list[int] = []
    if hourly:
        left.append(hourly - used[0] - int(hourly * RESERVE_FRACTION))
    if daily:
        left.append(daily - used[1] - int(daily * RESERVE_FRACTION))
    return max(0, min(left)) if left else -1


class BudgetRetryScheduler:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        get_sessions: Callable[[], SessionStore | None],
        get_store: Callable[[], LineageStore | None],
        worker_paused: Callable[[], bool] = lambda: False,
        challenge_ready: Callable[[str], bool] = lambda site: True,
        *,
        poll_seconds: float = POLL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._get_sessions = get_sessions
        self._get_store = get_store
        self._worker_paused = worker_paused
        self._challenge_ready = challenge_ready
        self._noticed: dict[str, float] = {}
        self._poll = poll_seconds
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="budget-retry")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        await asyncio.sleep(self._poll)
        while True:
            try:
                await self.tick()
                failures.ok("budget_retry")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("budget_retry", "请求额度重试调度一直失败", exc)
                logger.warning("budget retry tick failed", exc_info=True)
            await asyncio.sleep(self._poll)

    async def tick(self) -> int:
        """查一次: 对预算有余量、且有「预算用完被跳过」缺口的站排补抓; 返回排了几个任务."""
        sessions = self._get_sessions()
        if sessions is None or self._worker_paused():
            return 0
        if await self._repo.count_tasks([TaskStatus.QUEUED], [TaskType.SCRAPE]) > BUSY_QUEUED:
            return 0
        hot = self._get_hot()
        routes = {str(ct): [str(s) for s in sites] for ct, sites in hot.scraping.content_routes.items()}
        now = self._clock()
        wall_now = datetime.now(UTC)
        max_attempts = int(getattr(hot.scraping, "budget_retry_max_attempts", DEFAULT_MAX_ATTEMPTS))
        in_queue = await scrape_numbers_in_queue(self._repo)
        total = 0
        for site in sessions.sessions():
            wall = sessions.wall_clock()
            # 多账号站把各个可用账号的余量加起来; 预算还是满的 (或停用 / 掉登录) 的账号这一轮不算
            free = sum(self._room(account, wall) for account in sessions.open_accounts(site))
            count = min(BATCH, free // REQUESTS_PER_FILM)
            if count <= 0:
                continue
            ready = self._challenge_ready(site)
            gaps = await list_site_gaps(
                self._repo,
                self._get_store(),
                site,
                routes=routes,
                states=("circuit_skipped", "failed"),
                skip_bases=(SKIP_BASE,),
            )
            gaps = [g for g in gaps if g.state == "circuit_skipped" or g.reason in CHALLENGE_REASONS]
            waiting = [g for g in gaps if g.state == "failed"]
            if not ready:
                if waiting and now - self._noticed.get(site, float("-inf")) >= NOTICE_EVERY:
                    self._noticed[site] = now
                    logger.warning(
                        "site needs a manual challenge pass, retries are held", site=site, held=len(waiting)
                    )  # 提示: 去角落小窗点一下过盾
                gaps = [g for g in gaps if g.state == "circuit_skipped"]
            gaps = [g for g in gaps if g.source != "rescue"]  # 兜底行归 ``rescue_backoff``
            if any(g.state == "failed" for g in gaps):  # 同片同站另有失败行、退避重试还会排的过盾缺口也归它
                from .rescue_backoff import next_auto_retry_at  # 延迟导入: rescue_backoff 反过来用本模块

                auto, limit = hot.scraping.rescue_auto_retry, hot.scraping.rescue_retry_max
                owned = {
                    row.metadata_id
                    for row in await self._repo.unresolved_rescue_failures(site)
                    if next_auto_retry_at(row, auto_retry=auto, retry_max=limit) is not None
                }
                gaps = [g for g in gaps if g.state != "failed" or g.metadata_id not in owned]
            state = await self._repo.get_budget_retry_state(site, [g.number for g in gaps])
            gave_up = [
                g.number for g in gaps if (s := state.get(g.number)) and self._exhausted(s, max_attempts, wall_now)
            ]
            if gave_up and now - self._noticed.get(f"{site}:gave_up", float("-inf")) >= NOTICE_EVERY:
                self._noticed[f"{site}:gave_up"] = now
                logger.warning(
                    "budget retry gave up on films (attempt limit reached), not queued again automatically",
                    site=site,
                    count=len(gave_up),
                    max_attempts=max_attempts,
                    sample=gave_up[:5],
                )
            payloads: list[ScrapePayload] = []
            numbers: list[str] = []
            reset: list[str] = []
            for gap in gaps:
                if site_queued(in_queue, gap.number, site):
                    continue  # 队列里已经有会问这个站的同号刮削任务 (排队或在跑)
                if (known := state.get(gap.number)) is not None:
                    if self._exhausted(known, max_attempts, wall_now):
                        continue
                    if known[2] > wall_now:
                        continue  # 还没到下次最早时间
                    if wall_now - known[1] >= ATTEMPT_RESET_AFTER:
                        reset.append(gap.number)
                payloads.append(
                    ScrapePayload(
                        number=gap.number,
                        content_type=ContentType(gap.content_type),
                        variant=gap.variant,
                        fresh_sites=[site],
                        only_sites=[site],
                        no_organize=True,
                        own_retry=True,  # (fork)
                    )
                )
                numbers.append(gap.number)
                if len(payloads) >= count:
                    break
            if not payloads:
                continue
            with as_system_origin():  # 系统自动补抓: 归当天的「系统任务」组, 不混进手动的零散任务
                await self._repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
            await self._repo.record_budget_retry(
                site, numbers, next_at=wall_now + timedelta(seconds=REQUEUE_AFTER), now=wall_now, reset=reset
            )
            total += len(payloads)
            logger.info("budget retry queued", site=site, count=len(payloads), free_requests=free, gaps=len(gaps))
        return total

    @staticmethod
    def _room(session: SiteSession, now: float) -> int:
        """这个账号现在能给补抓的请求数; 停用 / 掉登录 / 预算用完为 0."""
        if session.circuit_open() or session.suspended_until is not None or session.budget_exhausted(now):
            return 0
        if not (session.hourly_limit or session.daily_limit):
            return BATCH * REQUESTS_PER_FILM
        return room(session.budget_used(now), session.hourly_limit, session.daily_limit)

    @staticmethod
    def _exhausted(state: tuple[int, datetime, datetime], max_attempts: int, wall_now: datetime) -> bool:
        attempts, last_at, _ = state
        return attempts >= max_attempts and wall_now - last_at < ATTEMPT_RESET_AFTER
