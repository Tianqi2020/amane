"""演员站点请求失败后按理由定期重排 (fork; 写法参照影片兜底的 ``handlers/rescue_backoff.py``, 互不依赖, 合并时可并成一个调度基类).

演员某个站最近一次尝试失败 (``Actor.raw[站]._stale``: age_verification / cloudflare_challenge / timeout / rate_limited ... 的失败类原因),
缓存模式下旧快照在 ``aggregate/stale.py`` 的冷却期 (``RETRY_COOLDOWN``, 如 24 小时) 内照常复用, 冷却一过 ``retry_decision`` 给 ``retry``,
但没有任务去触发. 这里挂在定时检查上补这个洞:

- 每 ``POLL_SECONDS`` (10 分钟) 一轮; 任务队列暂停、或排队的演员刮削多于 ``BUSY_QUEUED`` (20) 个时这一轮不排; 每轮最多 ``BATCH`` (20) 个;
- 对象: 快照带失败类 ``_stale`` 标记、冷却已过 (``retry_decision == "retry"``) 的 (演员, 站); 「查无此人 / 没有可用资料」(``not_found`` /
  ``no_usable_metadata``) 不是请求问题, 不排 (它们走每月更新);
- 每位演员每站最多 ``MAX_RETRIES`` (3) 次, 次数落库 (``actor_site_retries``); 站点后来取到了 (标记消失) 清零;
- 退避 (B4): 距上次排的时刻满 ``BACKOFF`` (1 / 6 / 24 小时) 才再排; 同一演员已有排队 / 在跑的演员刮削时不排、不计次数 (只数真正新建的);
  同一演员多个站到期时合成一条 ``only_sites=[...]``;
- 任务: ``ACTOR_SCRAPE`` 只请求点名的站 (``only_sites``), 其余站只用库里快照; 不补排整理 (``no_organize``); 优先级 ``-2`` (低于演员刮削后继的 -1).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from ..aggregate.stale import is_failure_reason, retry_decision, stale_reason
from ..db.models import TaskStatus
from ..db.task_group_context import as_system_origin
from ..enums import TaskType
from .actor_site_backfill import CrawlerSource, sync_new_profile_sites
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
BACKOFF: tuple[timedelta, ...] = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
"""第 n 次 (n >= 1) 排过之后要等多久才排下一次 (同影片兜底的 ``rescue_backoff.BACKOFF`` 档位); 超过档数沿用最后一档."""
NOT_REQUEST_PROBLEMS = frozenset({"not_found", "no_usable_metadata"})
"""页面本身没有这个人 / 没有可用资料: 重试没有意义."""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def retry_due(retries: int, last_retry_at: datetime | None, now: datetime) -> bool:
    """按上次排的时刻退避: 排过 n 次 (n >= 1) 后要等 ``BACKOFF[n - 1]`` 才到期 (1 / 6 / 24 小时); 没排过立即到期."""
    if retries <= 0 or last_retry_at is None:
        return True
    return now >= _aware(last_retry_at) + BACKOFF[min(retries - 1, len(BACKOFF) - 1)]


async def schedule_actor_retries(
    repo: Repository, hot: HotSettings, *, now: datetime | None = None, limit: int = BATCH
) -> int:
    """为到期的失败站点排只请求这些站的演员刮削; 返回排了几个任务.

    - 同一演员有多个站到期时合成一条 ``only_sites=[站, ...]``;
    - 按上次排的时刻退避 (``BACKOFF``), 避免每轮 (10 分钟) 都给次数 +1;
    - 同一演员已有排队中 / 在跑的演员刮削时这一轮不排、不计次数 (并入已有任务的不算新建).
    """
    if not hot.actor_scraping.auto_scrape:
        return 0
    stamp = now or datetime.now(UTC)
    state = await repo.actor_site_retry_state()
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
                retries >= MAX_RETRIES
                or retry_decision(snapshot, stamp) != "retry"
                or not retry_due(retries, last, stamp)
            ):
                continue
            due.setdefault(actor_id, []).append(site)
    # 站点后来取到了 (不再带失败标记): 次数清零
    await repo.clear_actor_site_retries([pair for pair in state if pair not in failing])
    if not due:
        return 0
    busy = await repo.active_actor_scrape_ids()
    picked = [actor_id for actor_id in sorted(due) if actor_id not in busy][:limit]
    if not picked:
        return 0
    with as_system_origin():
        await repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, only_sites=sorted(due[i]), no_organize=True) for i in picked],
            priority=PRIORITY,
        )
    await repo.mark_actor_sites_retried([(i, site) for i in picked for site in sorted(due[i])], now=stamp)
    return len(picked)


class ActorRetryScheduler:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        worker_paused: Callable[[], bool] = lambda: False,
        *,
        poll_seconds: float = POLL_SECONDS,
        crawlers: CrawlerSource | None = None,
    ) -> None:
        self._crawlers = crawlers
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
        """查一次: 队列暂停 / 正忙时不排, 否则排到期的重试; 返回排了几个.

        (fork) 顺带检查新增 / 新启用的资料站有没有对存量演员补抓过 (``actor_site_backfill``): 没有就排一次."""
        if self._worker_paused():
            return 0
        if await self._repo.count_tasks([TaskStatus.QUEUED], [TaskType.ACTOR_SCRAPE]) > BUSY_QUEUED:
            return 0
        try:
            with as_system_origin():  # (fork) 新启用资料站的存量补抓是系统自己排的, 不进手动的零散任务组
                await sync_new_profile_sites(self._repo, self._get_hot(), self._crawlers)
        except Exception:
            logger.warning("actor site backfill failed", exc_info=True)
        queued = await schedule_actor_retries(self._repo, self._get_hot())
        if queued:
            logger.info("actor site retries queued", count=queued)
        return queued
