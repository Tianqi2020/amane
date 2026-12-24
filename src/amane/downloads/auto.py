"""后台循环: 每分钟看有没有到期的 JavLibrary 想要写入 / 撤销 (入队 ``JAVLIBRARY_WANT``), 每 10 分钟对账一次 (入库的请求结束, 追踪项按停止条件停 / 重开).

只入队、不直接请求站点; 已有同类任务在排队 / 运行时不重复入队. 论坛搜索不在这里触发: 搜索只在用户点「马上开始」或交给定时任务 (``forum.auto``) 之后才会发生.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.models import JavlibraryWantPayload
from ..javlibrary_sync.want import WORK_STATES
from .service import DownloadService

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

CHECK_INTERVAL = 60.0
FIRST_DELAY = 120.0
RECONCILE_EVERY = timedelta(minutes=10)


class DownloadsAuto:
    def __init__(self, repo: Repository, config: ConfigManager) -> None:
        self._repo = repo
        self._service = DownloadService(repo, lambda: config.hot.forum)
        self._last_reconcile: datetime | None = None

    async def tick(self, now: datetime | None = None) -> tuple[int | None, bool]:
        """返回 (入队的任务 id 或 ``None``, 这次是否做了对账)."""
        now = now or datetime.now(UTC)
        reconciled = False
        if self._last_reconcile is None or now - self._last_reconcile >= RECONCILE_EVERY:
            self._last_reconcile = now
            with as_system_origin():  # 系统自动排的任务归当天「系统任务」组, 不进手动零散组
                await self._service.reconcile()
            reconciled = True
        task_id: int | None = None
        if await self._repo.download_jl_due(WORK_STATES, now, 1):
            with as_system_origin():
                task = await self._repo.create_task_if_none_active(TaskType.JAVLIBRARY_WANT, JavlibraryWantPayload())
            task_id = task.id if task is not None else None
        return task_id, reconciled

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                with failures.watch("downloads_auto", "自动下载检查一直失败"):
                    task_id, _ = await self.tick()
            except Exception:
                logger.warning("downloads auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("javlibrary want queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
