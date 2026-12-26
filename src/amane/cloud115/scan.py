"""盘点: 只读地把设置里指定的 115 文件夹列进本地文件索引 (``cloud115_files``). 范围见 ``scope.Scope``: 范围外的文件夹不请求, 文件不进索引.

一次盘点 = ``cloud115_scans`` 一行. 从根目录起逐个目录列完全部分页, 列完一个目录写一次库 (中途停下不丢已列的),
下次运行接着列本次还没列的目录; 全部列完才删掉本次没再见到的行 (被删或挪走的文件). 不改 115 上的任何东西.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from ..db.repos.cloud115 import ROOT_ID, ListedEntry, child_path
from .api import Cloud115Error, Entry, Rejected, StopReason, Unreachable, stop_reason
from .classify import derive

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from ..db.repository import Repository
    from .api import Cloud115Api
    from .classify import Classifier
    from .scope import Scope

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


async def list_all(api: Cloud115Api, dir_id: str, page_size: int) -> list[Entry]:
    """目录的全部内容 (逐页取完). 分页期间目录有变动时按 id 去重."""
    seen: dict[str, Entry] = {}
    offset = 0
    while True:
        page = await api.list_page(dir_id, offset, page_size)
        if not page.entries and offset == 0 and page.total > 0:  # 不能当空文件夹: 空的会被删掉
            raise Unreachable("115 目录列表不完整: 说有东西却没给出来")
        for entry in page.entries:
            seen.setdefault(entry.id, entry)
        offset += len(page.entries)
        if not page.entries or offset >= page.total:
            return list(seen.values())


async def ensure_folder(api: Cloud115Api, parent_id: str, name: str, page_size: int) -> tuple[str, bool]:
    """``parent_id`` 下叫 ``name`` 的文件夹的 id, 没有就建; 第二项表示是不是新建的."""
    for entry in await list_all(api, parent_id, page_size):
        if entry.is_dir and entry.name == name:
            return entry.id, False
    return await api.mkdir(parent_id, name), True


def listed_entries(entries: Iterable[Entry], dir_path: str, classifier: Classifier, scope: Scope) -> list[ListedEntry]:
    """一个目录的内容里要写进索引的: 范围内的文件, 以及全部子文件夹 (范围外的标 ``excluded``, 不再往下列)."""
    return [
        _to_listed(entry, dir_path, classifier, scope)
        for entry in entries
        if entry.is_dir or scope.covers(child_path(dir_path, entry.name))
    ]


def _to_listed(entry: Entry, dir_path: str, classifier: Classifier, scope: Scope) -> ListedEntry:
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
        excluded=entry.is_dir and not scope.enters(path),
    )


class Scanner:
    def __init__(
        self,
        api: Cloud115Api,
        repo: Repository,
        classifier: Classifier,
        *,
        scope: Scope,
        page_size: int,
        progress: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> None:
        self._api = api
        self._repo = repo
        self._classifier = classifier
        self._scope = scope
        self._page_size = page_size
        self._progress = progress
        self.report = ScanReport()

    async def run(self) -> ScanReport:
        scan = await self._repo.cloud115_open_scan()
        assert scan.id is not None
        report = self.report
        report.scan_id = scan.id
        report.dirs_listed = scan.dirs_listed
        report.entries_seen = scan.entries_seen
        # 接着上次的盘点时范围可能改过: 先按现在的范围清掉范围外的, 标好还要列的.
        await self._repo.cloud115_apply_scope(enters=self._scope.enters, covers=self._scope.covers)
        partial = await self._repo.cloud115_any_listed(scan.id)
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
        # 只有从头一次列完整棵树, 全部行才都是按现在的规则认的; 部分盘点、续做的在指纹对不上时不写新值,
        # 之后整表重算.
        fresh = scan.dirs_listed == 0 and not partial
        stale = not fresh and scan.rules_fp != self._classifier.fingerprint
        fingerprint = scan.rules_fp if stale else self._classifier.fingerprint
        report.removed = await self._repo.cloud115_finish_scan(scan.id, fingerprint)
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
        # 认番号是纯计算, 一个文件夹上千项时要零点几秒到几秒: 放线程里, 免得别的任务和界面跟着等.
        listed = await asyncio.to_thread(listed_entries, entries, dir_path, self._classifier, self._scope)
        await self._repo.cloud115_store_listing(scan_id, dir_id, dir_path, listed)
        self.report.dirs_listed += 1
        self.report.entries_seen += len(listed)
