"""演员站点请求失败后按理由定期重排 (fork; 写法参照影片兜底的 ``handlers/rescue_backoff.py``, 互不依赖, 合并时可并成一个调度基类).

演员某个站最近一次尝试失败 (``Actor.raw[站]._stale``: age_verification / cloudflare_challenge / timeout / rate_limited ... 的失败类原因),
缓存模式下旧快照在 ``aggregate/stale.py`` 的冷却期 (``RETRY_COOLDOWN``, 如 24 小时) 内照常复用, 冷却一过 ``retry_decision`` 给 ``retry``,
但没有任务去触发. 这里挂在定时检查上补这个洞:

- 每 ``POLL_SECONDS`` (10 分钟) 一轮; 任务队列暂停、或排队的演员刮削多于 ``BUSY_QUEUED`` (20) 个时这一轮不排; 每轮最多 ``BATCH`` (20) 个;
- 对象: 快照带失败类 ``_stale`` 标记、冷却已过 (``retry_decision == "retry"``) 的 (演员, 站); 「查无此人 / 没有可用资料」(``not_found`` /
  ``no_usable_metadata``) 不是请求问题, 不排 (它们走每月更新);
- 每位演员每站最多 ``MAX_RETRIES`` (3) 次, 次数落库 (``actor_site_retries``); 站点后来取到了 (标记消失) 清零;
- 任务: ``ACTOR_SCRAPE`` 只请求这个站 (``only_sites``), 其余站只用库里快照; 优先级 ``-2`` (低于演员刮削后继的 -1).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from ..aggregate.stale import is_failure_reason, retry_decision, stale_reason
from ..db.models import TaskStatus
from ..enums import TaskType
from .models import ActorScrapePayload

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger(__name__)

POLL_SECONDS = 600.0
BATCH = 20
BUSY_QUEUED = 20
PRIORITY = -2
MAX_RETRIES = 3
NOT_REQUEST_PROBLEMS = frozenset({"not_found", "no_usable_metadata"})
"""页面本身没有这个人 / 没有可用资料: 重试没有意义."""


async def schedule_actor_retries(
    repo: Repository, hot: HotSettings, *, now: datetime | None = None, limit: int = BATCH
) -> int:
    """为到期的失败站点排只请求这个站的演员刮削; 返回排了几个任务."""
    if not hot.actor_scraping.auto_scrape:
        return 0
    stamp = now or datetime.now(UTC)
    counts = await repo.actor_site_retry_counts()
    due: list[tuple[int, str]] = []
    failing: set[tuple[int, str]] = set()
    for actor_id, raw in await repo.list_actors_with_stale_snapshots():
        for site, snapshot in raw.items():
            reason = stale_reason(snapshot)
            if reason is None or not is_failure_reason(reason) or reason in NOT_REQUEST_PROBLEMS:
                continue
            failing.add((actor_id, site))
            if counts.get((actor_id, site), 0) >= MAX_RETRIES or retry_decision(snapshot, stamp) != "retry":
                continue
            due.append((actor_id, site))
    # 站点后来取到了 (不再带失败标记): 次数清零
    await repo.clear_actor_site_retries([pair for pair in counts if pair not in failing])
    due = due[:limit]
    if not due:
        return 0
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=[site]) for actor_id, site in due],
        priority=PRIORITY,
    )
    await repo.mark_actor_sites_retried(due, now=stamp)
    return len(due)


class ActorRetryScheduler:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        worker_paused: Callable[[], bool] = lambda: False,
        *,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._worker_paused = worker_paused
        self._poll = poll_seconds
        self._task: asyncio.Task[None] | None = None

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
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("actor site retry tick failed", exc_info=True)
            await asyncio.sleep(self._poll)

    async def tick(self) -> int:
        """查一次: 队列暂停 / 正忙时不排, 否则排到期的重试; 返回排了几个."""
        if self._worker_paused():
            return 0
        if await self._repo.count_tasks([TaskStatus.QUEUED], [TaskType.ACTOR_SCRAPE]) > BUSY_QUEUED:
            return 0
        queued = await schedule_actor_retries(self._repo, self._get_hot())
        if queued:
            logger.info("actor site retries queued", count=queued)
        return queued
