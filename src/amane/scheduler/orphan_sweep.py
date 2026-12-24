"""(fork) 没有影片用的空条目自动清掉: 影片写入以外让条目变空的路 (合并、规则改动、影片删除、改派出演) 置位请求,
另外启动后与每天各查一次补漏.

判定与维护页的整类清理完全相同 (``scan_orphans``: 收藏、锁定、清单、标记、真值列里还有名字的照旧保留), 做法也相同: 只在没有排队 / 运行中的
任务时删 (有就下一轮再来), 删前备份数据库并把删掉的整行写进 ``archive/``; 没有可删的不备份.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import structlog

from ..db.orphan_archive import write_orphan_archive
from ..db.orphan_requests import request_orphan_sweep, take_orphan_sweep_request
from ..db.repos.orphans import OrphanCleanupBusy
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database

logger = structlog.get_logger()

__all__ = ["CHECK_INTERVAL_SECONDS", "DAILY_SECONDS", "OrphanSweep", "request_on_groups"]

CHECK_INTERVAL_SECONDS = 600.0
DAILY_SECONDS = 86400.0
_BACKUP_KEEP = 3
_ARCHIVE_DIRNAME = "archive"


async def request_on_groups(group_ids: Sequence[int]) -> None:
    """分组做完的通知: 重算 / 查重 / 规则重跑改过分类与名单, 请求清一次 (空通知不算)."""
    if group_ids:
        request_orphan_sweep()


class OrphanSweep:
    def __init__(
        self, repo: Repository, db_path: Path, data_dir: Path, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._repo = repo
        self._db_path = db_path
        self._data_dir = data_dir
        self._clock = clock
        self._last: float | None = None

    async def tick(self) -> int:
        """到了每天一次的时间或有请求时清一次; 返回删掉的条数. 有任务在排队 / 运行时什么都不做, 请求留着."""
        due = self._last is None or self._clock() - self._last >= DAILY_SECONDS
        requested = take_orphan_sweep_request()
        if not (due or requested):
            return 0
        if await self._repo.has_active_tasks():
            if requested:
                request_orphan_sweep()
            return 0
        if not any(scan.items for scan in await self._repo.find_orphan_facets()):
            self._last = self._clock()
            return 0
        try:
            backup = await asyncio.to_thread(
                backup_sqlite_database,
                self._db_path,
                dest_dir=self._data_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="orphan-sweep",
            )
        except Exception:
            logger.error("orphan sweep backup failed, nothing deleted", exc_info=True)
            backup = None
        if backup is None:
            request_orphan_sweep()
            return 0
        try:
            scans = await self._repo.delete_orphan_facets()
        except OrphanCleanupBusy:
            request_orphan_sweep()
            return 0
        self._last = self._clock()
        archive = await asyncio.to_thread(write_orphan_archive, self._data_dir / _ARCHIVE_DIRNAME, scans)
        deleted = {str(scan.kind): [f"{item.id}:{item.name}" for item in scan.items] for scan in scans if scan.items}
        total = sum(len(names) for names in deleted.values())
        if total:
            logger.info(
                "orphan entries swept",
                total=total,
                deleted=deleted,
                backup=str(backup),
                archive=str(archive) if archive else None,
            )
        return total

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                request_orphan_sweep()
                logger.warning("orphan sweep failed", exc_info=True)
