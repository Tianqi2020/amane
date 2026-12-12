"""回收目录的后台清理: 启动后稍等一会儿, 之后每隔几小时按设置清理各库回收目录里到期或超容量的删除批次.

同一个定时循环还负责第一层来源库的维护事 (``run_sources_once``): 回收包超过 ``trash.retention_days`` 后真正删除,
超过 24 小时没提交的清理残留 ``.part`` 删除, 以及 ``sources.auto_purge`` 打开时的保留期清理 (每天最多一次).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..library.trash_janitor import PurgeSummary, purge_expired

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository
    from ..handlers import LibraryTaskLocks
    from ..sources.purge import SourcesPurger

logger = structlog.get_logger()

FIRST_RUN_DELAY_SECONDS = 120.0
RUN_INTERVAL_SECONDS = 6 * 3600.0
_BYTES_PER_GB = 1024**3


class TrashJanitor:
    """逐库清理. 与整理 / 删除任务共用同库锁: 锁被占用的库这一轮跳过, 不排队等."""

    def __init__(
        self,
        repo: Repository,
        config: ConfigManager,
        library_locks: LibraryTaskLocks,
        *,
        sources_purger: SourcesPurger | None = None,
    ) -> None:
        self._repo = repo
        self._config = config
        self._library_locks = library_locks
        self._sources_purger = sources_purger

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_RUN_DELAY_SECONDS)
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.warning("trash janitor round failed", exc_info=True)
            try:
                await self.run_sources_once()
            except Exception:
                logger.warning("sources janitor round failed", exc_info=True)
            await asyncio.sleep(RUN_INTERVAL_SECONDS)

    async def run_sources_once(self) -> None:
        """来源库维护: 回收包到期删除; 自动清理开着时再跑一次保留期清理 (内部限每天一次). 各自失败只记日志."""
        purger = self._sources_purger
        if purger is None:
            return
        hot = self._config.hot
        try:
            await purger.expire(trash_retention_days=hot.trash.retention_days)
        except Exception:
            logger.warning("sources purge package expiry failed", exc_info=True)
        try:
            await purger.cleanup_stale_parts()
        except Exception:
            logger.warning("sources purge stale part cleanup failed", exc_info=True)
        await purger.run_auto(
            enabled=hot.sources.auto_purge,
            retention_months=hot.sources.retention_months,
            scope=hot.sources.purge_scope,
        )

    async def run_once(self) -> dict[int, PurgeSummary]:
        """跑一轮, 返回各库的清理结果 (没清理过的库不在其中)."""
        settings = self._config.hot.trash
        if settings.retention_days <= 0 and settings.max_gb <= 0:
            return {}
        results: dict[int, PurgeSummary] = {}
        for library in await self._repo.list_libraries():
            if library.id is None:
                continue
            lock = await self._library_locks.get(library.id)
            if lock.locked():
                continue
            async with lock:
                summary = await purge_expired(
                    Path(library.path),
                    retention_days=settings.retention_days,
                    max_bytes=int(settings.max_gb * _BYTES_PER_GB),
                )
            if summary.batches or summary.failed:
                results[library.id] = summary
                logger.info(
                    "trash purged by retention",
                    library_id=library.id,
                    batches=summary.batches,
                    bytes=summary.bytes,
                    failed=len(summary.failed),
                )
        return results
