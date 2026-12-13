"""定时同步: 后台循环按设置到期时入队 ``PERFORMER_FLAG_SYNC`` (与手动「立即同步」同一路径, 已有同类任务在排队 / 运行时不重复入队)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskType
from ..handlers.performer_flag_sync import STORE_FILENAME, PerformerFlagSyncPayload
from .kinds import ListSource
from .store import ListStore

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

CHECK_INTERVAL = 3600.0
FIRST_DELAY = 120.0
CATCH_UP_DAYS = 1
"""NHpedia 还有没取过的演员页时, 隔这么多天再同步一批 (每批受 ``nhpedia_pages_per_run`` 限制)."""


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    parsed = datetime.fromisoformat(stamp)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def is_due(store: ListStore, *, interval_days: int, refresh_days: int, now: datetime) -> bool:
    last = max((t for t in [_parse(await store.last_success_at(s)) for s in ListSource] if t is not None), default=None)
    if last is None:
        return True
    if now - last >= timedelta(days=interval_days):
        return True
    stale = (now - timedelta(days=refresh_days)).isoformat(timespec="seconds")
    pending = await store.pages_to_fetch(ListSource.NHPEDIA, 1, stale_before=stale)
    return bool(pending) and now - last >= timedelta(days=CATCH_UP_DAYS)


class PerformerFlagAutoSync:
    def __init__(self, repo: Repository, config: ConfigManager, data_dir: Path) -> None:
        self._repo = repo
        self._config = config
        self._path = data_dir / STORE_FILENAME

    async def tick(self) -> int | None:
        """到期就入队, 返回任务 id; 没到期 / 未启用 / 已有任务返回 ``None``."""
        cfg = self._config.hot.performer_flag
        if not (cfg.enabled and cfg.auto_sync and (cfg.av_somurie or cfg.nhpedia)):
            return None
        store = ListStore(self._path)
        try:
            due = await is_due(
                store,
                interval_days=cfg.sync_interval_days,
                refresh_days=cfg.nhpedia_refresh_days,
                now=datetime.now(UTC),
            )
        finally:
            await store.close()
        if not due:
            return None
        task = await self._repo.create_task_if_none_active(TaskType.PERFORMER_FLAG_SYNC, PerformerFlagSyncPayload())
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                task_id = await self.tick()
            except Exception:
                logger.warning("performer flag auto sync check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("performer flag auto sync queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
