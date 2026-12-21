"""盘点: 只读地把整个 115 网盘 (排除的文件夹除外) 列进本地文件索引 (``cloud115_files``).

一次盘点 = ``cloud115_scans`` 一行. 从根目录起逐个目录列完全部分页, 列完一个目录写一次库 (中途停下不丢已列的),
下次运行接着列本次还没列的目录; 全部列完才删掉本次没再见到的行 (被删或挪走的文件). 不改 115 上的任何东西.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from ..db.repos.cloud115 import ROOT_ID, ListedEntry, child_path
from .api import Cloud115Error, Entry, Rejected, StopReason, stop_reason
from .classify import derive

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from ..db.repository import Repository
    from .api import Cloud115Api
    from .classify import Classifier

logger = structlog.get_logger()

_DIRS_PER_ROUND = 50


@dataclass
class ScanReport:
    scan_id: int = 0
    dirs_listed: int = 0
    entries_seen: int = 0
    vanished_dirs: int = 0
    """列的时候已经不在的目录 (盘点期间被删或挪走)."""
    removed: int = 0
    """盘点做完时删掉的旧行 (115 上已经没有的)."""
    finished: bool = False
    stopped: StopReason | None = None
    error: str | None = None


def is_excluded(path: str, excluded: Collection[str]) -> bool:
    return any(path == item or path.startswith(f"{item}/") for item in excluded)


async def list_all(api: Cloud115Api, dir_id: str, page_size: int) -> list[Entry]:
    """目录的全部内容 (逐页取完). 分页期间目录有变动时按 id 去重."""
    seen: dict[str, Entry] = {}
    offset = 0
    while True:
        page = await api.list_page(dir_id, offset, page_size)
        for entry in page.entries:
            seen.setdefault(entry.id, entry)
        offset += len(page.entries)
        if not page.entries or offset >= page.total:
            return list(seen.values())


def to_listed(entry: Entry, dir_path: str, classifier: Classifier, excluded: Collection[str]) -> ListedEntry:
    path = child_path(dir_path, entry.name)
    folders = [part for part in dir_path.split("/") if part]
    return ListedEntry(
        id=entry.id,
        name=entry.name,
        is_dir=entry.is_dir,
        size=entry.size,
        sha1=entry.sha1,
        pick_code=entry.pick_code,
        duration_s=entry.duration_s,
        definition=entry.definition,
        uploaded_at=entry.created_at,
        derived=derive(classifier, entry.name, entry.size, is_dir=entry.is_dir, folders=folders),
        excluded=entry.is_dir and is_excluded(path, excluded),
    )


class Scanner:
    def __init__(
        self,
        api: Cloud115Api,
        repo: Repository,
        classifier: Classifier,
        *,
        excluded: Collection[str],
        page_size: int,
        progress: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> None:
        self._api = api
        self._repo = repo
        self._classifier = classifier
        self._excluded = tuple(excluded)
        self._page_size = page_size
        self._progress = progress
        self.report = ScanReport()

    async def run(self, *, restart: bool = False) -> ScanReport:
        scan = await self._repo.cloud115_open_scan(restart=restart)
        assert scan.id is not None
        report = self.report
        report.scan_id = scan.id
        report.dirs_listed = scan.dirs_listed
        report.entries_seen = scan.entries_seen
        try:
            while True:
                pending = await self._repo.cloud115_dirs_to_list(scan.id, _DIRS_PER_ROUND)
                if not pending:
                    break
                for index, (dir_id, dir_path) in enumerate(pending):
                    await self._list_dir(scan.id, dir_id, dir_path)
                    if self._progress is not None:
                        await self._progress(
                            report.dirs_listed,
                            report.dirs_listed + len(pending) - index - 1,
                            f"已列 {report.dirs_listed} 个文件夹、{report.entries_seen} 项",
                        )
        except Cloud115Error as exc:
            report.stopped = stop_reason(exc)
            report.error = str(exc)
            await self._repo.cloud115_mark_scan_stopped(scan.id, report.stopped.value)
            logger.warning("cloud115 scan stopped", reason=report.stopped.value, error=str(exc))
            return report
        report.removed = await self._repo.cloud115_finish_scan(scan.id, self._classifier.fingerprint)
        report.finished = True
        return report

    async def _list_dir(self, scan_id: int, dir_id: str, dir_path: str) -> None:
        try:
            entries = await list_all(self._api, dir_id, self._page_size)
        except Rejected:
            if dir_id == ROOT_ID:
                raise
            # 盘点期间被删或挪走了: 挪走的会在新位置再列到.
            await self._repo.cloud115_drop_dir(dir_id)
            self.report.vanished_dirs += 1
            return
        listed = [to_listed(entry, dir_path, self._classifier, self._excluded) for entry in entries]
        await self._repo.cloud115_store_listing(scan_id, dir_id, dir_path, listed)
        self.report.dirs_listed += 1
        self.report.entries_seen += len(listed)
