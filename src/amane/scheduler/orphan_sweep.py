"""(fork) 没有影片用的空条目自动清掉: 影片写入以外让条目变空的路 (合并、规则改动、影片删除、改派出演) 置位请求,
另外启动后与每天各查一次补漏.

判定与维护页的整类清理完全相同 (``scan_orphans``: 收藏、锁定、清单、标记、真值列里还有名字的照旧保留), 做法也相同: 只在没有排队 / 运行中的
任务时删 (有就下一轮再来), 删前备份数据库并把删掉的整行写进 ``archive/`` (提交前写, 写不进就回滚); 没有可删的不备份.
连续出错时隔 1 小时、之后每天再试 (不每 10 分钟备份一次整库), 并进告警栏.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import structlog

from .. import failures
from ..db.orphan_archive import write_orphan_archive
from ..db.orphan_requests import request_orphan_sweep, take_orphan_sweep_request
from ..db.repos.orphans import OrphanCleanupBusy, OrphanKindScan
from ..db.repository import Repository
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database

logger = structlog.get_logger()

__all__ = ["CHECK_INTERVAL_SECONDS", "DAILY_SECONDS", "OrphanSweep", "request_on_groups"]

CHECK_INTERVAL_SECONDS = 600.0
DAILY_SECONDS = 86400.0
_RETRY_AFTER = (3600.0, DAILY_SECONDS)
"""连续第 1 次、第 2 次起出错后隔多久再试."""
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
        self._failed = 0
        self._retry_at = 0.0

    async def tick(self) -> int:
        """到了每天一次的时间或有请求时清一次; 返回删掉的条数. 有任务在排队 / 运行、或上次出错还没到重试时间时什么都不做, 请求留着."""
        if self._clock() < self._retry_at:
            return 0
        due = self._last is None or self._clock() - self._last >= DAILY_SECONDS
        requested = take_orphan_sweep_request()
        if not (due or requested):
            return 0
        try:
            total = await self._sweep()
        except OrphanCleanupBusy:
            request_orphan_sweep()
            return 0
        except Exception as exc:
            request_orphan_sweep()
            self._retry_at = self._clock() + _RETRY_AFTER[min(self._failed, len(_RETRY_AFTER) - 1)]
            self._failed += 1
            logger.error("orphan sweep failed, nothing deleted", attempts=self._failed, exc_info=True)
            failures.note(
                "orphan_sweep", "空条目清理没做成, 什么都没删", exc, threshold=1, hint="1 小时后、之后每天再试"
            )
            return 0
        self._failed, self._retry_at = 0, 0.0
        failures.ok("orphan_sweep")
        return total

    async def _sweep(self) -> int:
        if await self._repo.has_active_tasks():
            raise OrphanCleanupBusy
        if not any(scan.items for scan in await self._repo.find_orphan_facets()):
            self._last = self._clock()
            return 0
        backup = await asyncio.to_thread(
            backup_sqlite_database,
            self._db_path,
            dest_dir=self._data_dir / BACKUP_DIRNAME,
            keep=_BACKUP_KEEP,
            label="orphan-sweep",
        )
        if backup is None:
            raise OSError("数据库备份失败")
        written: list[Path | None] = []

        def archive(scans: list[OrphanKindScan]) -> None:
            written.append(write_orphan_archive(self._data_dir / _ARCHIVE_DIRNAME, scans))

        scans = await self._repo.delete_orphan_facets(before_commit=archive)
        self._last = self._clock()
        deleted = {str(scan.kind): [f"{item.id}:{item.name}" for item in scan.items] for scan in scans if scan.items}
        total = sum(len(names) for names in deleted.values())
        if total:
            logger.info(
                "orphan entries swept",
                total=total,
                deleted=deleted,
                backup=str(backup),
                archive=str(written[0]) if written and written[0] else None,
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
