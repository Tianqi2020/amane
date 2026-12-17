"""定时任务: 后台循环按设置 ``forum.cron`` (UTC, 默认 UTC 16:10 = 北京时间 0:10: 站方每日次数在北京时间 0 点重置, 晚 10 分钟) 入队 ``FORUM_SEARCH`` (与手动「立即搜索」同一路径, 已有同类任务在排队 / 运行时不重复入队).

总开关 ``forum.enabled`` 关着不入队.

用户在用电脑时任务推迟 (``StopReason.USER_ACTIVE``, 处理器让 ``ForumHub.defer_retry``): 15 分钟后 ``tick`` 再入队同样的任务 (不管这次推迟的是定时还是手动「立即搜索」), 一直到下一个 cron 触发时刻为止
(那时按 cron 正常入队并清掉重试, 一天一个「当天」); 重试时仍不空闲就再推迟 15 分钟. 重试时刻落在 ``forum-state.json``, 重启后读回 (已过期的下一次 ``tick`` 照常处理).
 进程重启后从下一个触发时刻起算, 不补跑错过的 (到期的追踪项下次照常处理); 改了 cron 马上按新值重算.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskType
from ..handlers.models import ForumSearchPayload
from ..scheduler.cron import next_run_after
from .hub import IDLE_RETRY_DELAY, LONG_DEFERRAL
from .offscreen import launch_blocker

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import ConfigManager, ForumConfig
    from ..db.repository import Repository
    from .errors import StopReason
    from .hub import ForumHub

logger = structlog.get_logger()

CHECK_INTERVAL = 60.0
FIRST_DELAY = 180.0


def next_run_at(cron: str, now: datetime) -> datetime:
    """``now`` 之后的下一次触发时间 (UTC; cron 各字段按 UTC 写, 默认 16:10 UTC = 北京时间 0:10)."""
    return next_run_after(cron, False, now)


class ForumAuto:
    def __init__(
        self,
        repo: Repository,
        config: ConfigManager,
        hub: ForumHub | None = None,
        blocker: Callable[[ForumConfig], StopReason | None] | None = None,
    ) -> None:
        self._repo = repo
        self._config = config
        self._hub = hub
        self._blocker = blocker or (lambda c: launch_blocker(c.window_mode, c.idle_minutes))
        self._next: datetime | None = None
        self._cron: str | None = None

    async def tick(self, now: datetime | None = None) -> int | None:
        """到点入队, 返回任务 id; 没到点 / 未启用 / 已有任务返回 ``None``."""
        cfg = self._config.hot.forum
        if not cfg.enabled:
            self._next = None
            self._clear_retry("disabled")
            return None
        now = now or datetime.now(UTC)
        if self._next is None or self._cron != cfg.cron:
            if self._next is None:
                self._expire_stale_deferral(cfg.cron, now)  # 启动后第一次检查: 停机期间过期的重试与计时不补
            self._cron = cfg.cron
            self._next = next_run_at(cfg.cron, now)
            return None
        if now < self._next:
            retry_at = self._hub.retry_at if self._hub is not None else None
            if retry_at is None or now < retry_at:
                return None
            if next_run_at(cfg.cron, retry_at - IDLE_RETRY_DELAY) <= now:
                self._drop_retry("superseded_by_schedule")  # 推迟之后已经到过一次定时: 取代这次重试, 不补跑
                return None
            # 推迟的搜索到点再试 (下一个 cron 触发时刻之前才会走到这里). 现在仍不适合启动浏览器 (用户在用电脑 / 锁屏 / 全屏)
            # 就不建任务, 只把重试时刻往后推; 入队成功才清掉重试时刻
            logger.info("forum retry due", retry_at=retry_at.isoformat())
            if self._hub is not None and (blocked := self._blocker(cfg)) is not None:
                self._hub.defer_retry(now, reason=str(blocked))
                return None
            task_id = await self._enqueue()
            if task_id is not None:
                self._drop_retry("enqueued")
            else:
                logger.debug("forum retry kept: a forum search is already queued or running")
            return task_id
        self._next = next_run_at(cfg.cron, now)
        self._drop_retry(
            "superseded_by_schedule"
        )  # 下一次定时到了: 它取代还没做的重试 (连续推迟的计时不清, 由处理器在真正没被推迟时清)
        return await self._enqueue()

    def _expire_stale_deferral(self, cron: str, now: datetime) -> None:
        """进程刚起来读回的推迟记录: 推迟之后已经到过一次定时就作废重试; 连续推迟的计时跨过了一次定时、或停机超过
        ``LONG_DEFERRAL`` 就清零重新计 (不能一重启就把停机时间算成「连续推迟超过 24 小时」报 warning)."""
        hub = self._hub
        if hub is None:
            return
        retry_at = hub.retry_at
        if retry_at is not None and next_run_at(cron, retry_at - IDLE_RETRY_DELAY) <= now:
            self._drop_retry("superseded_by_schedule")
        since = hub.deferred_since
        if since is not None and (now - since >= LONG_DEFERRAL or next_run_at(cron, since) <= now):
            hub.clear_deferral("stale_after_restart")

    def _drop_retry(self, reason: str) -> None:
        """只作废重试时刻; ``deferred_since`` 留给处理器 (入队的任务可能又被推迟)."""
        if self._hub is not None:
            self._hub.drop_retry(reason)

    def _clear_retry(self, reason: str) -> None:
        if self._hub is not None:
            self._hub.clear_deferral(reason)

    async def _enqueue(self) -> int | None:
        task = await self._repo.create_task_if_none_active(TaskType.FORUM_SEARCH, ForumSearchPayload())
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                task_id = await self.tick()
            except Exception:
                logger.warning("forum auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("forum search auto queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
