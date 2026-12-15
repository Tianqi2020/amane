"""SOURCES_BACKFILL: 把现有 ``metadata.raw`` 的每份站点快照与第 0 期归档补进第一层来源库 (``sources.db``).

只读主库与 jsonl, 只写 ``sources.db``; 可取消、可重跑 (幂等: 重跑不多出行). 抓取时间怎么补、取代关系怎么写见
``sources/backfill.py`` 的模块说明. SCRAPE 记录是补抓取时间的依据: 补全成功做过 (有 DONE 的本任务) 之前, 批量「清除已完成」保留 SCRAPE / ACTOR_SCRAPE 记录; 做过之后它们照常可清,
而 DONE 的本任务记录批量清除时一律留下, 作为「做过了」的依据.
回填前先对 ``sources.db`` 做一次在线备份 (新文件, 不动原库).
"""

from __future__ import annotations

import asyncio
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db.raw_archive import ARCHIVE_DIRNAME
from ..db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ..sources import runtime as sources_runtime
from ..sources.backfill import (
    DOWNLOAD_TASK_TYPES,
    BackfillCounts,
    BackfillItem,
    ResourceBackfillItem,
    ScrapeRecord,
    TaskWindowIndex,
    UrlSubjects,
    detail_url_of,
    infer_fetch_time,
    item_from_archive_row,
    read_archive_rows,
    resource_items,
    scrape_record_from_task,
    task_window_from_task,
    window_subject,
    write_resource_fetches,
    write_snapshots,
)
from ..sources.store import RESOURCE_FETCHES, SNAPSHOTS
from .models import SourcesBackfillPayload, SourcesBackfillResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..sources.store import SourcesStore

logger = structlog.get_logger()

__all__ = ["SourcesBackfillHandler"]

_PAGE = 200
_TASK_PAGE = 500
_BACKUP_KEEP = 5
_ARCHIVE_BATCH = _PAGE * 5


class SourcesBackfillHandler(TaskHandler[SourcesBackfillPayload, SourcesBackfillResult]):
    def __init__(self, repo: Repository, *, data_dir: Path | None) -> None:
        super().__init__(payload_t=SourcesBackfillPayload, result_t=SourcesBackfillResult)
        self._repo = repo
        self._data_dir = data_dir

    async def _scrape_index(self, result: SourcesBackfillResult) -> dict[int, list[ScrapeRecord]]:
        index: dict[int, list[ScrapeRecord]] = {}
        after = 0
        while True:
            page = await self._repo.list_done_scrape_tasks(after, _TASK_PAGE)
            if not page:
                return index
            for task in page:
                parsed = scrape_record_from_task(task.id, task.created_at, task.started_at, task.payload, task.result)
                if parsed is not None:
                    index.setdefault(parsed[0], []).append(parsed[1])
                result.scrape_tasks += 1
            after = page[-1].id

    async def _task_windows(self) -> TaskWindowIndex:
        windows = []
        after = 0
        while True:
            page = await self._repo.list_done_task_windows(after, _TASK_PAGE, DOWNLOAD_TASK_TYPES)
            if not page:
                return TaskWindowIndex(windows)
            for task in page:
                window = task_window_from_task(
                    task.id, task.started_at, task.finished_at, window_subject(task.type, task.result)
                )
                if window is not None:
                    windows.append(window)
            after = page[-1].id

    async def _actor_urls(self, urls: UrlSubjects) -> None:
        after = 0
        while True:
            page = await self._repo.list_backfill_actors(after, _PAGE)
            if not page:
                return
            for actor in page:
                urls.add_snapshots("actor", actor.id, actor.raw, key=str(actor.id))
            after = page[-1].id

    async def _resource_urls(self) -> set[str]:
        """``resources`` 表里的全部网址 (只读一遍, 给 ``UrlSubjects`` 当「要登记哪些网址」用, 快照里别的网址不占内存)."""
        wanted: set[str] = set()
        after = 0
        while True:
            page = await self._repo.list_backfill_resources(after, _PAGE)
            if not page:
                return wanted
            wanted.update(row.url for row in page)
            after = page[-1].id

    async def _backfill_resources(self, store: SourcesStore, result: SourcesBackfillResult, urls: UrlSubjects) -> None:
        """每行 ``resources`` 补下载记录 (当前版本 / 历史版本 / 取回原图); 规则见 ``sources.backfill.resource_items``."""
        windows = await self._task_windows()
        await self._actor_urls(urls)
        total = await self._repo.count_resource_rows()
        await self.report_progress(0, total, "resources")
        counts = BackfillCounts()
        after = 0
        done = 0
        while True:
            page = await self._repo.list_backfill_resources(after, _PAGE)
            if not page:
                break
            batch: list[ResourceBackfillItem] = []
            for row in page:
                batch.extend(
                    resource_items(
                        url=row.url,
                        content_hash=row.content_hash,
                        size=row.size,
                        mime_type=row.mime_type,
                        meta=row.meta,
                        downloaded_at=row.downloaded_at,
                        windows=windows,
                        subjects=urls.of(row.url),
                        owner=urls.unique(row.url),
                    )
                )
            result.resource_rows_seen += len(batch)
            counts.add(await write_resource_fetches(store, batch))
            result.resources_scanned += len(page)
            after = page[-1].id
            done += len(page)
            await self.report_progress(done, total, "resources")
        result.resource_written = counts.total_written
        result.resource_written_by_basis = dict(sorted(counts.written.items()))
        result.resource_duplicates = counts.duplicates
        conn = await store.connection()
        async with conn.execute(f"SELECT time_basis, COUNT(*) FROM {RESOURCE_FETCHES} GROUP BY time_basis") as cur:
            result.resource_totals_by_basis = {str(basis): int(count) for basis, count in await cur.fetchall()}

    async def handle(self, payload: SourcesBackfillPayload) -> TaskResult[SourcesBackfillResult]:
        store = sources_runtime.get_store()
        if store is None:
            return TaskResult(False, error="来源库未启用")
        result = SourcesBackfillResult()
        totals = BackfillCounts()

        if self._data_dir is not None:
            backup = await asyncio.to_thread(
                backup_sqlite_database,
                Path(store.path),
                dest_dir=self._data_dir / BACKUP_DIRNAME,
                keep=_BACKUP_KEEP,
                label="sources-backfill",
            )
            result.backup = str(backup) if backup is not None else None

        index = await self._scrape_index(result)
        url_subjects = UrlSubjects(await self._resource_urls())
        total = await self._repo.count_metadata_rows()
        await self.report_progress(0, total, "metadata")
        after = 0
        done = 0
        while True:
            page = await self._repo.list_backfill_metadata(after, _PAGE)
            if not page:
                break
            items: list[BackfillItem] = []
            for row in page:
                records = index.get(row.id, [])
                url_subjects.add_snapshots("movie", row.id, row.raw, key=row.number)
                for site_key, snapshot in row.raw.items():
                    if not isinstance(snapshot, dict):
                        continue
                    result.snapshots_seen += 1
                    when = infer_fetch_time(records, site_key, snapshot, row.updated_at)
                    items.append(
                        BackfillItem(
                            subject_kind="movie",
                            subject_key=row.number,
                            site_key=site_key,
                            payload=snapshot,
                            fetched_at=when.fetched_at,
                            time_basis=when.time_basis,
                            metadata_id=row.id,
                            task_id=when.task_id,
                            note=when.note,
                            detail_url=detail_url_of(snapshot),
                        )
                    )
            totals.add(await write_snapshots(store, items))
            result.metadata_scanned += len(page)
            after = page[-1].id
            done += len(page)
            await self.report_progress(done, total, "metadata")

        await self.report_progress(0, 0, "archive")
        archive_dir = self._data_dir / ARCHIVE_DIRNAME if self._data_dir is not None else None
        if archive_dir is not None:
            files: set[str] = set()
            lines = read_archive_rows(archive_dir)
            try:
                while True:
                    # 读 jsonl 是阻塞 IO, 一批一批放进线程里读, 不堵事件循环
                    chunk = await asyncio.to_thread(lambda: list(islice(lines, _ARCHIVE_BATCH)))
                    if not chunk:
                        break
                    batch: list[BackfillItem] = []
                    for name, _line, row in chunk:
                        files.add(name)
                        result.archive_rows += 1
                        item = item_from_archive_row(row)
                        if item is None:
                            result.archive_skipped += 1
                            continue
                        batch.append(item)
                    totals.add(await write_snapshots(store, batch))
            finally:
                try:
                    lines.close()
                except ValueError:
                    # 生成器还在另一个线程里跑 (取消时放进线程的读取还没返回): 关不掉就算了, 不能盖掉正在传播的取消异常
                    logger.warning("sources backfill: archive reader still busy while closing")
            result.archive_files = len(files)

        await self._backfill_resources(store, result, url_subjects)

        result.snapshots_empty = totals.empty
        result.duplicates = totals.duplicates
        result.written = totals.total_written
        result.written_by_basis = dict(sorted(totals.written.items()))
        conn = await store.connection()
        async with conn.execute(f"SELECT time_basis, COUNT(*) FROM {SNAPSHOTS} GROUP BY time_basis") as cur:
            result.totals_by_basis = {str(basis): int(count) for basis, count in await cur.fetchall()}
        logger.info(
            "sources backfill completed",
            metadata=result.metadata_scanned,
            snapshots=result.snapshots_seen,
            written=result.written,
            duplicates=result.duplicates,
            archive_rows=result.archive_rows,
        )
        return TaskResult(True, result=result)
