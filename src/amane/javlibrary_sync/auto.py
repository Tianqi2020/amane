"""定时同步: 后台循环按设置里的 cron (本机时间) 到点入队 ``JAVLIBRARY_SYNC`` (与手动「立即同步」同一路径, 已有同类任务在排队 / 运行时不重复入队).

总开关关着不入队. 进程重启后从下一个 cron 时刻起算, 不补跑错过的; 改了 cron 马上按新值重算.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.models import JavlibrarySyncPayload
from ..scheduler.cron import next_run_after

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

CHECK_INTERVAL = 60.0
FIRST_DELAY = 150.0


class JavlibrarySyncAuto:
    def __init__(self, repo: Repository, config: ConfigManager) -> None:
        self._repo = repo
        self._config = config
        self._next: datetime | None = None
        self._cron: str | None = None

    async def tick(self, now: datetime | None = None) -> int | None:
        """到点入队, 返回任务 id; 没到点 / 未启用 / 已有任务返回 ``None``."""
        cfg = self._config.hot.javlibrary_sync
        if not cfg.enabled:
            self._next = None
            return None
        now = now or datetime.now(UTC)
        if self._next is None or self._cron != cfg.cron:
            self._cron = cfg.cron
            self._next = next_run_after(cfg.cron, True, now)
            return None
        if now < self._next:
            return None
        self._next = next_run_after(cfg.cron, True, now)
        with as_system_origin():  # 定时任务归当天「系统任务」组
            task = await self._repo.create_task_if_none_active(TaskType.JAVLIBRARY_SYNC, JavlibrarySyncPayload())
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                with failures.watch("javlibrary_auto", "JavLibrary 自动同步检查一直失败"):
                    task_id = await self.tick()
            except Exception:
                logger.warning("javlibrary sync auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("javlibrary sync auto queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
