"""请求预算用完 / 过盾暂时过不去而被跳过的站, 条件恢复后自动补抓 (fork 自有).

过盾失败 (``cloudflare_challenge`` / ``browser_paused`` / ``corner_*``) 同理: 这类任务本身照常结束 (不占工作位等人), 缺口留在补抓清单里;
浏览器通道不再暂停后 (用户在角落小窗点过了、暂停到期) 才排补抓, 不会一批全部烧掉; 暂停期间每小时在日志里提示一次「需要去角落小窗点一下」.

站点设置里的 ``hourly_limit`` / ``daily_limit`` 用完后, 该站这次刮削被「跳过」(不算失败也不熔断); 第二层记下逐站结论 ``skipped`` /
``budget_exhausted`` (``lineage/site_gaps.py`` 里叫 ``circuit_skipped`` 缺口). 只靠人去「补抓」清单里点, 预算一恢复就没人接着做. 这里挂在定时检查上:

- 只看有预算上限的站, 该站现在预算有余量 (没有被总闸挡住) 才排; 一轮排的片数不超过 ``剩余额度 // REQUESTS_PER_FILM`` (留一点余量),
  也不超过 ``BATCH``, 余下的下一轮接着排, 所以不会一下子又把预算用光;
- 只补抓这个站 (``only_sites``, ``fresh_sites``): 别的站只读库里的快照, 不重刮; 一律不整理, 低优先级 (``-2``);
- 多站刮削里只是某个站预算用完的, 整部片照旧用别的站完成 (跳过的站记进缺口), 这里再补这一个站;
  整个刮削只限定了这一个站 (``only_sites``) 又被跳过的任务也一样走这条路, 任务本身照常结束, 不占着工作位等预算;
- 已经排过、还没补上的片 ``REQUEUE_AFTER`` 内不重复排 (进程内记, 重启后重新来过);
- 登录熔断 / 账号被停用的站由别的机制管 (清单里的 ``circuit_skipped`` 依据只取 ``budget_exhausted``), 队列暂停或排队的刮削很多时这一轮不排.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskStatus
from ..enums import TaskType
from ..lineage.site_gaps import list_site_gaps
from ..parsing import ContentType
from .models import ScrapePayload

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository
    from ..lineage.store import LineageStore
    from ..net.site_session import SessionStore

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
        self._queued: dict[tuple[str, int], float] = {}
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
            except asyncio.CancelledError:
                raise
            except Exception:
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
        self._queued = {k: t for k, t in self._queued.items() if now - t < REQUEUE_AFTER}
        total = 0
        for site, session in sessions.sessions().items():
            wall = sessions.wall_clock()
            limited = bool(session.hourly_limit or session.daily_limit)
            if limited and session.budget_exhausted(wall):
                continue  # 预算还是满的: 等下一轮
            if session.circuit_open() or session.suspended_until is not None:
                continue
            free = (
                room(session.budget_used(wall), session.hourly_limit, session.daily_limit)
                if limited
                else BATCH * REQUESTS_PER_FILM
            )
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
            payloads: list[ScrapePayload] = []
            keys: list[tuple[str, int]] = []
            for gap in gaps:
                key = (site, gap.metadata_id)
                if key in self._queued:
                    continue
                payloads.append(
                    ScrapePayload(
                        number=gap.number,
                        content_type=ContentType(gap.content_type),
                        variant=gap.variant,
                        fresh_sites=[site],
                        only_sites=[site],
                        no_organize=True,
                    )
                )
                keys.append(key)
                if len(payloads) >= count:
                    break
            if not payloads:
                continue
            await self._repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
            for key in keys:
                self._queued[key] = now
            total += len(payloads)
            logger.info("budget retry queued", site=site, count=len(payloads), free_requests=free, gaps=len(gaps))
        return total
