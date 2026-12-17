"""定时任务: 后台循环按设置 ``forum.cron`` (UTC, 默认 UTC 16:10 = 北京时间 0:10: 站方每日次数在北京时间 0 点重置, 晚 10 分钟) 入队 ``FORUM_SEARCH`` (与手动「立即搜索」同一路径, 已有同类任务在排队 / 运行时不重复入队).

总开关 ``forum.enabled`` 关着不入队.

用户在用电脑时任务推迟 (``StopReason.USER_ACTIVE``, 处理器让 ``ForumHub.defer_retry``): 15 分钟后 ``tick`` 再入队同样的任务 (不管这次推迟的是定时还是手动「立即搜索」), 一直到下一个 cron 触发时刻为止
(那时按 cron 正常入队并清掉重试, 一天一个「当天」); 重试时仍不空闲就再推迟 15 分钟. 重试时刻只在进程内, 重启后丢失.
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
            self._clear_retry()
            return None
        now = now or datetime.now(UTC)
        if self._next is None or self._cron != cfg.cron:
            self._cron = cfg.cron
            self._next = next_run_at(cfg.cron, now)
            return None
        if now < self._next:
            retry_at = self._hub.retry_at if self._hub is not None else None
            if retry_at is None or now < retry_at:
                return None
            # 推迟的搜索到点再试 (下一个 cron 触发时刻之前才会走到这里). 现在仍不适合启动浏览器 (用户在用电脑 / 锁屏 / 全屏)
            # 就不建任务, 只把重试时刻往后推; 入队成功才清掉重试时刻
            if self._hub is not None and self._blocker(cfg) is not None:
                self._hub.defer_retry(now)
                return None
            task_id = await self._enqueue()
            if task_id is not None:
                self._drop_retry()
            return task_id
        self._next = next_run_at(cfg.cron, now)
        self._drop_retry()  # 下一次定时到了: 它取代还没做的重试 (连续推迟的计时不清, 由处理器在真正没被推迟时清)
        return await self._enqueue()

    def _drop_retry(self) -> None:
        """只作废重试时刻; ``deferred_since`` 留给处理器 (入队的任务可能又被推迟)."""
        if self._hub is not None:
            self._hub.retry_at = None

    def _clear_retry(self) -> None:
        if self._hub is not None:
            self._hub.clear_deferral()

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
