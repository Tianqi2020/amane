"""后台循环: 片库影片有增减、判定规则有改动、上次补查没查完或隔了一天, 就排一次 ``COMPILATION_SYNC``."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.compilation_sync import LAST_FULL, PENDING, RERUN, SIGNATURE
from ..handlers.models import CompilationSyncPayload
from .judge import signature_with_rules
from .store import COMPILATION_DB_NAME, CompilationStore

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

CHECK_INTERVAL = 600.0
FIRST_DELAY = 180.0
MIN_GAP = timedelta(hours=1)
"""批量入库时合成一次重算, 没查完的也隔这么久再接着查."""
MAX_GAP = timedelta(days=1)


def is_due(*, last_run: str | None, changed: bool, pending: bool, now: datetime) -> bool:
    if last_run is None:
        return True
    gap = now - datetime.fromisoformat(last_run)
    return gap >= MAX_GAP or (gap >= MIN_GAP and (changed or pending))


class CompilationAuto:
    def __init__(self, repo: Repository, config: ConfigManager, data_dir: Path) -> None:
        self._repo = repo
        self._config = config
        self._path = data_dir / COMPILATION_DB_NAME

    async def tick(self) -> int | None:
        """到期或有没补上的重算 (``RERUN``) 就入队, 返回任务 id."""
        cfg = self._config.hot.compilation
        if not cfg.enabled:
            return None
        signature = signature_with_rules(await self._repo.compilation_signature())
        store = CompilationStore(self._path)
        try:
            due = is_due(
                last_run=await store.get_state(LAST_FULL),
                changed=signature != await store.get_state(SIGNATURE),
                pending=cfg.lookup and int(await store.get_state(PENDING) or 0) > 0,
                now=datetime.now(UTC),
            )
            rerun = bool(await store.get_state(RERUN))
        finally:
            await store.close()
        if not (due or rerun):
            return None
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(
                TaskType.COMPILATION_SYNC, CompilationSyncPayload(online=due)
            )
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                with failures.watch("compilation_auto", "合集识别的定时检查一直出错"):  # (fork)
                    task_id = await self.tick()
            except Exception:
                logger.warning("compilation auto sync check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("compilation sync queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
