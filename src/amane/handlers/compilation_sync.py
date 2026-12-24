"""COMPILATION_SYNC (fork): 补查 avbase 的收录关系, 重算哪些影片是合集、各收录了什么. 见 ``docs/dev/compilation.md``.

先读已留存的网页, 再按设置联网补查, 被站点挡住时照常用已有的数据重算. 只写 ``compilations.db``、主库的结果表与影片标签, 不动文件.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..compilation.archive import read_archived_pages
from ..compilation.lookup import LookupReport, plan_lookups, run_lookups
from ..compilation.models import SoundResult
from ..compilation.service import Library, load_library, recompute
from ..compilation.sound.store import SOUND_DB_NAME, SoundStore
from ..compilation.store import COMPILATION_DB_NAME, CompilationStore, now_iso
from ..crawlers.base import Crawler
from ..enums import SiteName
from .hot_source import HotSource
from .models import CompilationSyncPayload, CompilationSyncResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..db.repository import Repository
    from ..sources import RawPageStore, SourcesStore

__all__ = ["CompilationSyncHandler", "CompilationSyncPayload", "CompilationSyncResult"]

logger = structlog.get_logger()

LAST_RUN = "last_run"
LAST_FULL = "last_full"
"""上一次带补查的重算."""
SIGNATURE = "signature"
PENDING = "pending"


async def _heard(path: Path) -> list[SoundResult]:
    """声纹比过的结果; 没取过声纹时为空."""
    if not path.exists():
        return []
    store = SoundStore(path)
    try:
        return await store.results()
    finally:
        await store.close()


class CompilationSyncHandler(TaskHandler[CompilationSyncPayload, CompilationSyncResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        factory: CrawlerFactory,
        *,
        data_dir: Path | None,
        sources_store: SourcesStore | None = None,
        raw_page_store: RawPageStore | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=CompilationSyncPayload, result_t=CompilationSyncResult)
        self._repo = repo
        self._hot = hot
        self._factory = factory
        self._data_dir = data_dir
        self._sources_store = sources_store
        self._raw_page_store = raw_page_store
        self._hot_source = hot_source

    async def handle(self, payload: CompilationSyncPayload) -> TaskResult[CompilationSyncResult]:
        cfg = (self._hot_source.hot() if self._hot_source is not None else self._hot).compilation
        if not cfg.enabled:
            return TaskResult(True, result=CompilationSyncResult(skipped="合集识别未启用"))
        if self._data_dir is None:
            return TaskResult(False, error="没有数据目录, 无法保存收录关系")
        store = CompilationStore(self._data_dir / COMPILATION_DB_NAME)
        try:
            signature = await self._repo.compilation_signature()
            archived = await self._read_archive(store)
            library = await load_library(self._repo)
            report = LookupReport()
            if payload.online and cfg.lookup:
                report = await self._look_up(store, library, cfg.lookup_requests)
            await self.report_progress(0, 1, "重算合集")
            stats = await recompute(
                self._repo, library, await store.load_works(), await _heard(self._data_dir / SOUND_DB_NAME)
            )
            await store.set_state(LAST_RUN, now_iso())
            if payload.online:  # 不联网的一次没有补查, 不能让后台循环以为这些影片已经查过
                await store.set_state(SIGNATURE, signature)
                await store.set_state(PENDING, str(report.pending))
                await store.set_state(LAST_FULL, now_iso())
        finally:
            await store.close()
        return TaskResult(
            True,
            result=CompilationSyncResult(
                archived=archived,
                requests=report.requests,
                works=report.works,
                pending=report.pending,
                stopped=report.stopped,
                films_judged=stats.judged,
                kinds=stats.kinds,
                links=stats.links,
                tags_changed=stats.tags_changed,
            ),
        )

    async def _read_archive(self, store: CompilationStore) -> int:
        if self._sources_store is None or self._raw_page_store is None:
            return 0
        try:
            return await read_archived_pages(store, self._sources_store, self._raw_page_store)
        except Exception:
            # 留存库不可用时只是少一批现成的数据, 下次续读
            logger.warning("compilation archive read failed", exc_info=True)
            return 0

    async def _look_up(self, store: CompilationStore, library: Library, limit: int) -> LookupReport:
        crawler = await self._factory.get(str(SiteName.AVBASE))
        if not isinstance(crawler, Crawler):
            return LookupReport(stopped="avbase 来源不可用")
        held = await self._repo.marked_numbers([film.number for film in library.films])
        queries = plan_lookups(
            [film for film in library.films if film.number not in held],
            await store.load_works(),
            await store.lookups(),
            now=datetime.now(UTC),
        )
        total = min(limit, len(queries))

        async def progress(done: int) -> None:
            await self.report_progress(min(done, total), total, "查 avbase 收录关系")

        report = await run_lookups(crawler.client, store, queries, limit=limit, on_request=progress)
        if report.stopped is not None:
            logger.warning("compilation lookup stopped", reason=report.stopped, requests=report.requests)
        return report
