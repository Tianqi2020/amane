"""COMPILATION_SYNC (fork): 补查 avbase 的收录关系, 重算哪些影片是合集、各收录了什么. 见 ``docs/dev/compilation.md``.

先读已留存的网页, 再按设置联网补查, 被站点挡住时照常用已有的数据重算. 只写 ``compilations.db``、主库的结果表与影片标签, 不动文件;
找到 DUGA 大封面的影片另排「只重做图片」.
系列清单里缺日文标题的作品也在这里补 (片库、avbase、javbus) (``series_titles.py``), 不随合集判定.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import task_issues
from ..compilation.archive import read_archived_pages
from ..compilation.covers import new_covers, small_covers
from ..compilation.judge import signature_with_rules
from ..compilation.lookup import (
    LookupReport,
    plan_cover_lookups,
    plan_javbus_lookups,
    plan_lookups,
    plan_title_lookups,
    run_lookups,
    unchecked_members,
)
from ..compilation.models import ReissuePair
from ..compilation.numbers import number_key
from ..compilation.service import Library, RecomputeStats, load_library, recompute
from ..compilation.sound.store import SOUND_DB_NAME, SoundStore
from ..compilation.store import COMPILATION_DB_NAME, CompilationStore, now_iso
from ..crawlers.base import Crawler
from ..enums import SiteName, TaskType
from ..parsing import ContentType
from ..scheduler.interactive import interactive_priority
from ..task_warnings import TaskWarning
from .hot_source import HotSource
from .models import CompilationSyncPayload, CompilationSyncResult, ScrapePart, ScrapePayload
from .protocol import FollowupTask, TaskHandler, TaskResult
from .series_classify import SeriesKindClassifier
from .series_titles import fetch_javbus_titles, fill_series_titles

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..db.repos.compilations import CoverRow
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from ..sources import RawPageStore, SourcesStore

__all__ = ["CompilationSyncHandler", "CompilationSyncPayload", "CompilationSyncResult"]

logger = structlog.get_logger()

_SOUNDS_EVERY = 10
"""补查时每隔多少个请求看一次有没有新的声纹结果."""
LAST_RUN = "last_run"
LAST_FULL = "last_full"
"""上一次带补查的重算."""
SIGNATURE = "signature"
PENDING = "pending"
RERUN = "rerun"
"""重算期间又有改动 (接口排不进新任务): 非空时本次结束后补排一次不联网重算."""


def _image_redo(film: CoverRow) -> FollowupTask:
    """按库里的快照重挑图片并下载, 不为它请求来源站, 不整理."""
    payload = ScrapePayload(
        number=film.number,
        content_type=ContentType(film.content_type),
        variant=film.variant,
        parts={ScrapePart.images},
        no_organize=True,
    )
    return FollowupTask(
        key=f"image-redo:{film.metadata_id}",
        task_type=TaskType.SCRAPE,
        payload=payload.model_dump(mode="json"),
        priority=-1,
    )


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
        resource_store: ResourceStore | None = None,
        classifier: SeriesKindClassifier | None = None,
    ) -> None:
        super().__init__(payload_t=CompilationSyncPayload, result_t=CompilationSyncResult)
        self._repo = repo
        self._hot = hot
        self._factory = factory
        self._data_dir = data_dir
        self._sources_store = sources_store
        self._raw_page_store = raw_page_store
        self._hot_source = hot_source
        self._resource_store = resource_store
        self._classifier = classifier or SeriesKindClassifier(repo)

    async def handle(self, payload: CompilationSyncPayload) -> TaskResult[CompilationSyncResult]:
        cfg = (self._hot_source.hot() if self._hot_source is not None else self._hot).compilation
        if not cfg.enabled:
            return TaskResult(True, result=CompilationSyncResult(skipped="合集识别未启用"))
        if self._data_dir is None:
            return TaskResult(False, error="没有数据目录, 无法保存收录关系")
        store = CompilationStore(self._data_dir / COMPILATION_DB_NAME)
        try:
            signature = signature_with_rules(await self._repo.compilation_signature())
            archived = await self._read_archive(store)
            library = await load_library(self._repo)
            films: list[CoverRow] = []
            if payload.online and self._resource_store is not None:
                films = await small_covers(self._repo, self._resource_store)
            untitled = await self._fill_titles(store)  # (fork) 手头有的先补上, 剩下的才去问
            report = LookupReport()
            if payload.online and cfg.lookup:
                report = await self._look_up(store, library, cfg.lookup_requests, films, untitled)
                if report.works:
                    untitled = await self._fill_titles(store)
                await self._ask_javbus(store, report, cfg.lookup_requests, untitled)
            await self.report_progress(0, 1, "重算合集")
            stats = await self._recompute(store, library, lookup=cfg.lookup)
            await store.set_state(LAST_RUN, now_iso())
            if payload.online:  # 不联网的一次没有补查, 不能让后台循环以为这些影片已经查过
                await store.set_state(SIGNATURE, signature)
                await store.set_state(PENDING, str(report.pending))
                await store.set_state(LAST_FULL, now_iso())
            offers = new_covers(films, await store.load_works(), await store.cover_offers())
            await store.mark_offered({film.metadata_id: urls for film, urls in offers})  # 最后写: 前面中断的下次重排
            followups = [_image_redo(film) for film, _ in offers]
            if await store.get_state(RERUN):
                followups.append(self._rerun())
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
                locked_skipped=stats.locked_skipped,
                covers=len(offers),
            ),
            followups=followups,
            # (fork, Q609) 任务列表要看得出这次没查完
            warnings=[TaskWarning(step="合集补查中途停下, 之后自动接着查", reason=report.stopped)]
            if report.stopped
            else [],
        )

    def _rerun(self) -> FollowupTask:
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        return FollowupTask(
            key="compilation-rerun",
            task_type=TaskType.COMPILATION_SYNC,
            payload=CompilationSyncPayload(online=False).model_dump(mode="json"),
            priority=interactive_priority(hot, TaskType.COMPILATION_SYNC),
        )

    async def _fill_titles(self, store: CompilationStore) -> list[str]:
        works = await store.load_works()
        return await fill_series_titles(self._repo, works, self._classifier)

    async def _ask_javbus(
        self, store: CompilationStore, report: LookupReport, limit: int, untitled: Sequence[str]
    ) -> None:
        """(fork) avbase 问过仍缺日文标题的番号问 javbus, 用 avbase 剩下的请求额度; avbase 被挡住时照常."""
        works, looked_up = await store.load_works(), await store.lookups()
        numbers = plan_javbus_lookups(untitled, works, looked_up, now=datetime.now(UTC))
        if not numbers:
            return
        crawler = await self._factory.get(str(SiteName.JAVBUS))
        if not isinstance(crawler, Crawler):
            return

        async def progress(done: int) -> None:
            await self.report_progress(done, len(numbers), "查 javbus 系列标题")

        part = await fetch_javbus_titles(
            self._repo,
            crawler,
            store,
            numbers,
            self._classifier,
            limit=limit - report.requests,
            on_request=progress,
        )
        report.requests += part.requests
        report.pending += part.pending  # 额度不够或被挡住时, 后台循环隔一阵接着查
        report.stopped = report.stopped or part.stopped
        if part.stopped is not None:
            logger.warning("javbus title lookup stopped", reason=part.stopped, requests=part.requests)

    async def _read_archive(self, store: CompilationStore) -> int:
        if self._sources_store is None or self._raw_page_store is None:
            return 0
        try:
            return await read_archived_pages(store, self._sources_store, self._raw_page_store)
        except Exception:
            # 留存库不可用时只是少一批现成的数据, 下次续读
            logger.warning("compilation archive read failed", exc_info=True)
            return 0

    async def _recompute(self, store: CompilationStore, library: Library, *, lookup: bool) -> RecomputeStats:
        """重算, 结论变了的番号让收它的系列清单跟着重分 (只按规则, 不问大模型)."""
        await store.set_state(RERUN, "")  # 须在读用户修改之前: 之后的改动会再记下
        hints = await self._repo.compilation_series_kinds()
        stats = await self._judge_library(store, library, lookup=lookup)
        latest = await self._repo.compilation_series_kinds()
        changed = {key for key in hints.keys() | latest.keys() if hints.get(key) != latest.get(key)}
        await self._align_series(changed)
        return stats

    async def _align_series(self, numbers: Collection[str]) -> None:
        if not numbers:
            return
        try:
            catalogs = await self._repo.series_catalog_ids_for_numbers(numbers)
            if catalogs:
                await self._classifier.classify(catalogs, None, use_llm=False)
        except Exception as exc:
            # 清单种类只是跟随结果, 下次分类还会对上; 不让合集重算因它失败
            logger.warning("series catalog alignment failed", exc_info=True)
            task_issues.warn("系列清单跟随合集识别结果", f"{len(numbers)} 个番号", exc)

    async def _judge_library(self, store: CompilationStore, library: Library, *, lookup: bool) -> RecomputeStats:
        works = await store.load_works()
        unchecked: Collection[str] | None = None  # 关掉补查时不会再有发售日, 只能照名单算
        if lookup:
            skip = set(await store.lookups())
            unchecked = await asyncio.to_thread(unchecked_members, library.films, works, skip)
        facts = await self._repo.series_work_facts()
        owned = {number_key(film.number) for film in library.films}
        twins = {
            ReissuePair(later, earlier)
            for later, earlier in ((number_key(a), number_key(b)) for a, b in facts.reissues)
            if later != earlier and later in owned and earlier in owned
        }
        splits = frozenset(number_key(number) for number in facts.splits)
        if self._data_dir is None or not (path := self._data_dir / SOUND_DB_NAME).exists():
            return await recompute(self._repo, library, works, unchecked=unchecked, twins=twins, splits=splits)
        sounds = SoundStore(path)
        try:
            mark = await sounds.unjudged()
            stats = await recompute(self._repo, library, works, await sounds.results(), unchecked, twins, splits)
            if mark is not None:
                await sounds.judged(mark)
        finally:
            await sounds.close()
        return stats

    async def _new_sounds(self) -> bool:
        if self._data_dir is None or not (path := self._data_dir / SOUND_DB_NAME).exists():
            return False
        sounds = SoundStore(path)
        try:
            return await sounds.unjudged() is not None
        finally:
            await sounds.close()

    async def _look_up(
        self,
        store: CompilationStore,
        library: Library,
        limit: int,
        films: Sequence[CoverRow],
        untitled: Sequence[str],
    ) -> LookupReport:
        crawler = await self._factory.get(str(SiteName.AVBASE))
        if not isinstance(crawler, Crawler):
            return LookupReport(stopped="avbase 来源不可用")
        report, total = LookupReport(), 0

        async def progress(requests: int) -> None:
            done = report.requests + requests
            await self.report_progress(min(done, total), total, "查 avbase 收录关系")
            # 补查一次约半小时, 其间有新的声纹结果先算进去, 不让用户等到补查结束
            if done % _SOUNDS_EVERY == 0 and await self._new_sounds():
                await self._recompute(store, library, lookup=True)

        # 查到的作品会带出新的名单, 名单里的片也要查: 一直查到没有可查的或请求用完. 查过的词都有记录, 不会重复
        while True:
            works = await store.load_works()
            looked_up, now = await store.lookups(), datetime.now(UTC)
            queries = await asyncio.to_thread(plan_lookups, library.films, works, looked_up, now=now)
            queries += await asyncio.to_thread(
                plan_cover_lookups, [film.number for film in films], works, looked_up, now=now
            )
            # (fork) 系列清单缺的标题排在最后, 不挤掉前面的
            planned = {query.term for query in queries}
            titles = await asyncio.to_thread(plan_title_lookups, untitled, works, looked_up, now=now)
            queries += [query for query in titles if query.term not in planned]
            report.pending = len(queries)
            if not queries or report.stopped is not None or report.requests >= limit:
                break
            total = min(limit, report.requests + len(queries))
            part = await run_lookups(crawler.client, store, queries, limit=limit - report.requests, on_request=progress)
            report.requests += part.requests
            report.works += part.works
            report.stopped = part.stopped
        if report.stopped is not None:
            logger.warning("compilation lookup stopped", reason=report.stopped, requests=report.requests)
        return report
