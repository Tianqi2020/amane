"""测试 amane.pipeline - ScrapeHandler 和 RefreshHandler"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import structlog
from pydantic import ValidationError

from amane.aggregate import AggregatedMetadata
from amane.aggregate.unmask import original_sha256
from amane.aggregate.unmask_llm import UnmaskRuling
from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import FetchOptions, FileDuration, MediaMetadata, SearchQuery
from amane.db.models import MediaFileStatus, Task, TaskStatus, TaskType
from amane.db.repos import UnmaskDecisionInput
from amane.enums import GenreMappingAction, GenreMappingOrigin, MetadataField, SiteName, UnmaskDecisionAction
from amane.handlers import CacheKind, RefreshHandler, RefreshPayload, ScanMode, ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_module
from amane.library import (
    CleanupInventory,
    InventorySource,
    InventoryStore,
    LibraryFileKind,
    LibraryHit,
    scan_inventory,
    subtitle_judgement,
)
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure
from amane.observability import Recorder
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord, failed_site_reasons
from amane.parsing import ContentType
from amane.plugins.models import SourceDescriptor

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

# --- 辅助类 ---


_ZH_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今天的天气真不错,我们一起去公园散步吧。\n\n2\n00:00:04,000 --> 00:00:06,000\n好的,我马上就来,请你稍等一下。\n"
_JA_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n2\n00:00:04,000 --> 00:00:06,000\nはい、すぐに行きますので、少し待ってください。\n"
_ZH_JA_SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\n今天的天气真不错,我们一起去公园散步吧。\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n好的,我马上就来,请你稍等一下。\nはい、すぐに行きますので、少し待ってください。\n"
)
# 中日双语: 中文行占对白行一半 (>= ZH_LINE_SHARE_CHINESE), 判中文; 重复几遍让样例像一份真字幕.
_ZH_JA_SRT = _ZH_JA_SRT * 6


class MockCrawler:
    name = SiteName.JAVDB

    def __init__(self, client=None):
        self.client = client

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {
                "number": "MIDV-123",
                "title": "Mock Title",
                "actors": ["Actor A"],
                "tags": ["Zzzz"],
                "studio": "MockStudio",
            }
        )


class EmptySearchCrawler:
    """返回空搜索结果的爬虫"""

    name = SiteName.FC2

    def __init__(self, client=None):
        self.client = client

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return None


class FakeFactory:
    """伪造的 CrawlerFactory, 返回预配置的爬虫实例"""

    def __init__(self, crawlers: dict):
        self._crawlers = crawlers

    async def get(self, name: str):
        return self._crawlers.get(name)

    async def get_crawlers(self, names: Iterable[str]) -> dict:
        result = {}
        for name in names:
            crawler = await self.get(name)
            if crawler is not None:
                result[name] = crawler
        return result


@pytest.fixture
def factory():
    return FakeFactory({"javdb": MockCrawler()})


@pytest.fixture
def handler(repo, factory, resource_store):
    return ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=HotSettings())


# --- ScrapeHandler 测试 ---


class TestScrapeHandler:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_successful_scrape(self, repo: Repository, handler):
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )
        assert result.success is True
        # 验证元数据已存储
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.title == "Mock Title"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_file_renumbered_during_scrape_is_not_linked(self, repo: Repository, resource_store, monkeypatch):
        """(fork) 刮削进行中监控把行改成了新番号: 跑完不把行挂回旧番号的影片 (Q506 复核)."""
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        media_id = media.id
        assert media_id is not None

        class Renaming(MockCrawler):
            async def fetch(self, query, options=None):
                await repo.update_media_file(media_id, number="ABC-008", status=MediaFileStatus.PENDING)
                return await super().fetch(query, options)

        handler = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": Renaming()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        identity = AsyncMock()
        monkeypatch.setattr(scrape_module, "update_identity", identity)
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        row = await repo.get_media_file(media_id)
        assert row is not None
        assert (row.number, row.metadata_id, row.status) == ("ABC-008", None, MediaFileStatus.PENDING)
        identity.assert_not_awaited()  # 不给改了番号的文件记指向旧影片的身份待审

    @pytest.mark.asyncio(loop_scope="function")
    async def test_copy_duration_is_passed_to_crawlers(self, repo: Repository, resource_store):
        """文件所在副本的总时长 (多段相加) 与片长核对容差随 SearchQuery 交给来源; 没读过时长为 None."""
        seen: list[SearchQuery] = []

        class Spy(MockCrawler):
            async def fetch(self, query, options=None):
                seen.append(query)
                return await super().fetch(query, options)

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": Spy()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        known = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        assert known.id is not None
        await repo.update_media_file(known.id, duration=147 * 60.0)
        await h.handle(ScrapePayload(media_file_id=known.id, number="MIDV-123", content_type=ContentType.CENSORED))
        unknown = await repo.create_media_file(library_id=1, path="/media/MIDV-124.mp4")
        await h.handle(ScrapePayload(media_file_id=unknown.id, number="MIDV-124", content_type=ContentType.CENSORED))

        video_info = HotSettings().video_info
        assert seen[0].file_duration == FileDuration(
            147 * 60.0, video_info.duration_tolerance_percent, video_info.duration_tolerance_minutes
        )
        assert seen[1].file_duration is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_payload_content_type_lands_on_new_entry(self, repo: Repository, resource_store):
        """payload 的条目类型写进新建条目, 不按番号重新推断."""
        factory = RecordingFactory({"javdb": MockCrawler()})
        config = _config_with({ContentType.WESTERN: [SiteName.JAVDB]})
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        media = await repo.create_media_file(library_id=1, path="/media/MD-0123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MD-0123", content_type=ContentType.WESTERN)
        )

        assert result.success is True
        metadata = await repo.get_metadata_by_number("MD-0123")
        assert metadata is not None
        assert metadata.content_type is ContentType.WESTERN

    @pytest.mark.asyncio(loop_scope="function")
    async def test_skips_locked_fields_end_to_end(self, repo: Repository, handler):
        """自动刮削跳过锁定字段, 未锁定字段正常更新, 锁定字段的来源标注保留."""
        seeded = await repo.upsert_metadata(
            number="MIDV-123", title="Manual", tags=["keep"], field_sources={"title": "manual-src"}
        )
        assert seeded.id is not None
        await repo.set_metadata_locks(seeded.id, [MetadataField.TITLE])

        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        updated = await repo.get_metadata_by_number("MIDV-123")
        assert updated is not None
        assert updated.title == "Manual"
        assert updated.tags == ["Zzzz"]
        assert updated.field_sources["title"] == "manual-src"
        assert updated.locked_fields == ["title"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_reports_determinate_progress(self, repo: Repository, handler):
        """ScrapeHandler 上报 determinate 进度: 字段获取 → materialize → done."""
        events: list[tuple[int, int, str]] = []

        async def capture(current: int, total: int, message: str = "") -> None:
            events.append((current, total, message))

        handler.set_progress_callback(capture)
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )
        assert result.success is True

        assert events
        total = events[-1][1]
        assert total > 0
        assert events[0] == (0, total, "fetch")
        assert events[-1] == (total, total, "done")
        assert all(t == total for _, t, _ in events)
        assert [c for c, _, _ in events] == sorted(c for c, _, _ in events)
        assert any(m == "materialize" for _, _, m in events)
        # 获取结束抬到标量满分 (= total - 2, 留给 materialize/persist)
        assert any(c == total - 2 and m == "fetch" for c, _, m in events)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_updates_media_file_status(self, repo: Repository, handler):
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        assert media.id is not None
        await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )
        updated = await repo.get_media_file(media.id)
        assert updated is not None
        assert updated.status == MediaFileStatus.SCRAPED

    @pytest.mark.asyncio(loop_scope="function")
    async def test_missing_payload_fields_raises(self, handler):
        """parse_payload 在字段缺失时抛出异常"""
        with pytest.raises((TypeError, KeyError, ValidationError)):
            handler.parse_payload({"media_file_id": 1})

    @pytest.mark.asyncio(loop_scope="function")
    async def test_no_results_marks_failed(self, repo: Repository, resource_store, tmp_path: Path):
        """所有爬虫返回空结果时标记失败, 站点明细随失败结果返回"""
        empty_factory = FakeFactory({"javdb": EmptySearchCrawler()})
        h = ScrapeHandler(
            repo=repo,
            factory=empty_factory,
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/TEST-001.mp4")
        # 站点明细来自 `Recorder`, 没有它时失败载荷只有 `failed_sites`.
        recorder = Recorder.begin(
            tmp_path, Task(id=91, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={}), HotSettings()
        )
        try:
            with structlog.testing.capture_logs() as logs:
                result = await h.handle(
                    ScrapePayload(media_file_id=media.id, number="TEST-001", content_type=ContentType.CENSORED)
                )
        finally:
            recorder.close()

        assert result.success is False
        (warned,) = [e for e in logs if e["event"] == "no data found from any source"]
        assert warned["log_level"] == "warning"
        # 失败也要带结果载荷, 否则界面只剩一句错误, 说不清是哪个站点怎么了.
        assert result.result is not None
        assert result.result.metadata_id is None
        assert result.result.failed_sites == ["javdb"]
        assert [(row.site, row.outcome, row.reason) for row in result.result.outcomes] == [
            ("javdb", "failed", "no_usable_metadata")
        ]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("deeps_hits", [True, False])
    async def test_fallback_fields_reach_result_on_both_paths(
        self, repo: Repository, resource_store, tmp_path: Path, deeps_hits: bool
    ):
        """通用站没有、专属站按前缀被跳过: 兜底放行的统计随成功 / 失败两种结果带出."""

        class SkippedDeeps:
            name = SiteName.DEEPS

            def accepts(self, query) -> bool:
                return False

            def routes_by_prefix(self) -> bool:
                return True

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                return MediaMetadata(number="NEW-001", title="Deeps Title") if deeps_hits else None

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": EmptySearchCrawler(), "deeps": SkippedDeeps()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/NEW-001.mp4")
        recorder = Recorder.begin(
            tmp_path, Task(id=92, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={}), HotSettings()
        )
        try:
            result = await h.handle(
                ScrapePayload(media_file_id=media.id, number="NEW-001", content_type=ContentType.CENSORED)
            )
        finally:
            recorder.close()

        assert result.result is not None
        assert result.success is deeps_hits
        assert result.result.skipped_by_prefix == ["deeps"]
        assert result.result.fallback_sites == ["deeps"]
        assert result.result.fallback_hits == (["deeps"] if deeps_hits else [])
        by_site = {row.site: row for row in result.result.outcomes}
        assert by_site["deeps"].fallback_route is True
        assert by_site["javdb"].fallback_route is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_empty_scalars_with_image_still_succeeds(self, repo: Repository, resource_store):
        """标量全空但有海报 → 仍算抓到数据, 不整单失败."""

        class PosterOnlyCrawler:
            name = SiteName.JAVDB

            def __init__(self, client=None):
                self.client = client

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                return MediaMetadata(number=query.number, poster_urls=["http://p.jpg"])

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": PosterOnlyCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/POSTER-001.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="POSTER-001", content_type=ContentType.CENSORED)
        )
        assert result.success is True
        assert result.result is not None
        assert result.result.field_sources == {}
        metadata = await repo.get_metadata_by_number("POSTER-001")
        assert metadata is not None
        assert metadata.poster_urls == ["http://p.jpg"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_locked_source_preserved_when_scalars_empty(self, repo: Repository, resource_store):
        """标量全空的成功刮削也不冲掉锁定字段的来源标注."""
        seeded = await repo.upsert_metadata(number="POSTER-001", title="Manual", field_sources={"title": "manual-src"})
        assert seeded.id is not None
        await repo.set_metadata_locks(seeded.id, [MetadataField.TITLE])

        class PosterOnlyCrawler:
            name = SiteName.JAVDB

            def __init__(self, client=None):
                self.client = client

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                return MediaMetadata(number=query.number, poster_urls=["http://p.jpg"])

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": PosterOnlyCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/POSTER-001.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="POSTER-001", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        metadata = await repo.get_metadata_by_number("POSTER-001")
        assert metadata is not None
        assert metadata.title == "Manual"
        assert metadata.field_sources == {"title": "manual-src"}
        assert metadata.poster_urls == ["http://p.jpg"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_declared_source_receives_partial_result(self, repo: Repository, resource_store):
        """第二段来源收到第一段已定值的标量与已抓到的图片地址, 第一段来源收到 None."""

        class RecordingFetcher:
            def __init__(self, metadata: MediaMetadata) -> None:
                self._metadata = metadata
                self.partials: list[AggregatedMetadata | None] = []

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                self.partials.append(query.partial_result)
                return self._metadata

        # 两段同一部片 (发售日一致): 第二段新站与主群没有任何正面一致时会 held (不供值), 这里要它供图.
        declared = RecordingFetcher(
            MediaMetadata(number="PHASE-001", title="FromDeclared", release="2020-01-01", poster_urls=["http://p2.jpg"])
        )
        first_phase = RecordingFetcher(
            MediaMetadata(number="PHASE-001", title="FromPhase1", release="2020-01-01", poster_urls=["http://p1.jpg"])
        )
        catalog = (SourceDescriptor(id="javdb", name="javdb", traits=frozenset({"needs_partial"})),)
        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"dmm": first_phase, "javdb": declared}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            source_catalog=catalog,
        )
        media = await repo.create_media_file(library_id=1, path="/media/PHASE-001.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="PHASE-001", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        assert first_phase.partials == [None]
        assert len(declared.partials) == 1
        # dmm 是默认路由里各标量字段的链首且在第一段已返回, 其取值必须出现在第二段的入参上.
        assert declared.partials[0] is not None
        assert declared.partials[0].title == "FromPhase1"
        assert declared.partials[0].poster_urls == ["http://p1.jpg"]
        # 段间只作参考: 入库列表仍按字段链拼接两段贡献.
        metadata = await repo.get_metadata_by_number("PHASE-001")
        assert metadata is not None
        assert metadata.poster_urls == ["http://p1.jpg", "http://p2.jpg"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_builtin_trait_defers_without_injected_catalog(self, repo: Repository, resource_store):
        """未注入来源目录时, 内置来源的 traits 由 profile 合成的 descriptor 提供."""

        class RecordingFetcher:
            def __init__(self, metadata: MediaMetadata) -> None:
                self._metadata = metadata
                self.partials: list[AggregatedMetadata | None] = []

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                self.partials.append(query.partial_result)
                return self._metadata

        declared = RecordingFetcher(MediaMetadata(number="PHASE-002", title="FromOfficial"))
        first_phase = RecordingFetcher(MediaMetadata(number="PHASE-002", title="FromDMM"))
        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"dmm": first_phase, "official": declared}),
            resource_store=resource_store,
            pipeline_config=_config_with({ContentType.CENSORED: [SiteName.DMM, SiteName.OFFICIAL]}),
        )
        media = await repo.create_media_file(library_id=1, path="/media/PHASE-002.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="PHASE-002", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        assert first_phase.partials == [None]
        assert declared.partials[0] is not None
        assert declared.partials[0].title == "FromDMM"

    @pytest.mark.parametrize(
        ("content_type", "expect_internal"),
        [
            (ContentType.CENSORED, True),
            (ContentType.WESTERN, False),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_materializes_poster_by_content_type(
        self, repo: Repository, resource_store, content_type: ContentType, expect_internal: bool
    ):
        """有 web_client 时, scrape 物化: 仅有码与无码把偏矮的候选裁成内部海报."""
        from typing import ClassVar, cast

        from PIL import Image

        from amane.media.pipeline import RESOURCE_URL_PREFIX
        from amane.net.http import WebClient

        class ImgCrawler:
            name = SiteName.JAVDB

            def __init__(self, client=None):
                pass

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                return MediaMetadata(
                    number="MIDV-123",
                    title="T",
                    thumb_urls=["https://s/t.jpg"],
                    poster_urls=["https://s/p.jpg"],
                )

        class FakeWebClient:
            sizes: ClassVar = {"https://s/t.jpg": (800, 538), "https://s/p.jpg": (300, 420)}

            async def download(self, url, dest, **kwargs) -> bool:
                dest.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", self.sizes[url], "blue").save(dest)
                return True

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": ImgCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            web_client=cast("WebClient", FakeWebClient()),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=content_type))
        assert result.success is True
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.poster_urls is not None and len(metadata.poster_urls) == 1
        if expect_internal:
            assert metadata.poster_urls[0].startswith(RESOURCE_URL_PREFIX)  # 内部派生 (裁剪)
        else:
            assert metadata.poster_urls == ["https://s/p.jpg"]  # 外部候选原样
        assert metadata.thumb_urls == ["https://s/t.jpg"]  # 外部原样


# --- content_routes 资格真值 + 有序路由 ---


class RecordingFactory:
    """记录被请求的站点名, 返回这些名字对应的 MockCrawler."""

    def __init__(self, available: dict):
        self._available = available
        self.requested: list[str] = []

    async def get_crawlers(self, names):
        self.requested = list(names)
        return {n: self._available[n] for n in names if n in self._available}


def _config_with(routes, field_priority=None, field_blacklist=None):
    scraping = ScrapingConfig(
        content_routes=routes,
        # 本组测试只看主路由: 兜底来源 (第三段) 的请求另见 test_scrape_rescue.py.
        rescue_routes={ct: [] for ct in ContentType},
        rescue_routes_seen=ScrapingConfig().rescue_routes_seen,
        field_priority=field_priority or {},
        field_blacklist=field_blacklist or {},
        preferred_fields=[],
    )
    return HotSettings(scraping=scraping)


class TestContentRoutesFiltering:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_only_routed_sites_requested(self, repo: Repository, resource_store):
        """content_routes 决定 content_type 下哪些站点被请求."""
        available = {
            "javdb": MockCrawler(),
            "dmm": MockCrawler(),
            "javbus": MockCrawler(),
        }
        factory = RecordingFactory(available)
        config = _config_with({ContentType.CENSORED: [SiteName.JAVDB, SiteName.DMM]})
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        assert set(factory.requested) == {SiteName.JAVDB, SiteName.DMM}
        assert SiteName.JAVBUS not in factory.requested

    @pytest.mark.asyncio(loop_scope="function")
    async def test_empty_route_returns_error(self, repo: Repository, resource_store):
        """content_routes 对应项为空列表时该类型刮削失败."""
        factory = RecordingFactory({"javbus": MockCrawler()})
        config = _config_with({ContentType.CENSORED: [SiteName.JAVBUS], ContentType.FC2: []})
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        media = await repo.create_media_file(library_id=1, path="/media/FC2-1.mp4")
        result = await h.handle(ScrapePayload(media_file_id=media.id, number="FC2-1", content_type=ContentType.FC2))

        assert result.success is False
        assert result.error is not None
        assert "没有可用来源" in result.error

    @pytest.mark.asyncio(loop_scope="function")
    async def test_prefer_outside_route_not_requested(self, repo: Repository, resource_store):
        """prefer 不在 route 内的站不会被 get_crawlers 请求."""
        available = {
            "javdb": MockCrawler(),
            "iqqtv": MockCrawler(),
        }
        factory = RecordingFactory(available)
        config = _config_with(
            {ContentType.CENSORED: [SiteName.JAVDB]}, {MetadataField.TITLE: [SiteName.IQQTV, SiteName.JAVDB]}
        )
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        assert list(factory.requested) == [SiteName.JAVDB]
        assert SiteName.IQQTV not in factory.requested

    @pytest.mark.asyncio(loop_scope="function")
    async def test_title_blacklist_uses_next_site(self, repo: Repository, resource_store):
        """title 排除 javdb 后取 dmm; studio 仍可用 javdb."""

        class TitledCrawler:
            def __init__(self, title: str, studio: str):
                self._title = title
                self._studio = studio

            async def fetch(self, query, options=None) -> MediaMetadata | None:
                return MediaMetadata.model_validate(
                    {"number": "MIDV-123", "title": self._title, "studio": self._studio}
                )

        factory = RecordingFactory(
            {
                "javdb": TitledCrawler("FromJavDB", "StudioJavDB"),
                "dmm": TitledCrawler("FromDMM", "StudioDMM"),
            }
        )
        config = _config_with(
            {ContentType.CENSORED: [SiteName.JAVDB, SiteName.DMM]},
            field_blacklist={MetadataField.TITLE: [SiteName.JAVDB]},
        )
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )
        assert result.success is True

        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.title == "FromDMM"
        assert metadata.studio == "StudioJavDB"
        assert set(factory.requested) == {SiteName.JAVDB, SiteName.DMM}


class TestRawCacheWriteback:
    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("raw_sites", "use_cache", "expected_sites", "expected_title"),
        [
            (
                frozenset({"freejavbt", "javdb"}),
                frozenset({CacheKind.metadata}),
                frozenset({"freejavbt", "javdb"}),
                "CachedJavDB",
            ),
            (
                frozenset({"freejavbt"}),
                frozenset({CacheKind.metadata}),
                frozenset({"freejavbt", "javdb"}),
                "Mock Title",
            ),
            (frozenset({"freejavbt", "javdb"}), frozenset(), frozenset({"freejavbt", "javdb"}), "Mock Title"),
        ],
        ids=["removed-site-preserved", "new-site-added", "force-replaces-fetched-site"],
    )
    async def test_metadata_cache_raw_is_replace_add_only(
        self,
        repo: Repository,
        resource_store,
        raw_sites: frozenset[str],
        use_cache: frozenset[CacheKind],
        expected_sites: frozenset[str],
        expected_title: str,
    ):
        """raw 一律只替换/新增: 强制刮削 (不复用快照) 也只替换本次取到的站, 没查的站快照保留 (数据三层)."""
        raw: dict[str, dict] = {}
        if "freejavbt" in raw_sites:
            raw["freejavbt"] = MediaMetadata.model_validate({"number": "MIDV-123", "title": "FreeTitle"}).model_dump()
        if "javdb" in raw_sites:
            raw["javdb"] = MediaMetadata.model_validate({"number": "MIDV-123", "title": "CachedJavDB"}).model_dump()
        await repo.upsert_metadata("MIDV-123", raw=raw)

        config = _config_with({ContentType.CENSORED: [SiteName.JAVDB]})
        factory = RecordingFactory({"javdb": MockCrawler()})
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)

        result = await h.handle(
            ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED, use_cache=set(use_cache))
        )
        assert result.success is True

        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert set(metadata.raw) == expected_sites
        assert metadata.raw["javdb"]["title"] == expected_title
        if "freejavbt" in expected_sites:
            assert metadata.raw["freejavbt"]["title"] == "FreeTitle"


# --- 翻译集成测试 ---


class TestScrapeGenreCanonicalization:
    """标签收敛不依赖翻译: 没有翻译器也丢生成型与属性类标签、按类别表合并同义写法."""

    class _TagCrawler(MockCrawler):
        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return MediaMetadata.model_validate(
                {"number": "MIDV-123", "title": "T", "tags": ["寝取", "高清", "中文字幕", "潮吹き", "潮吹", "Zzzz"]}
            )

    @pytest.mark.asyncio(loop_scope="function")
    async def test_canonicalizes_without_translator(self, repo: Repository, resource_store):
        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": self._TagCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")

        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        assert result.result is not None and result.result.translation_failed == []
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.tags == ["NTR", "潮吹", "Zzzz"]
        assert metadata.raw["javdb"]["tags"][:2] == ["寝取", "高清"]

    class _SiteTags(MockCrawler):
        def __init__(self, tags: list[str]) -> None:
            super().__init__()
            self.tags = tags

        async def fetch(self, query, options=None) -> MediaMetadata | None:
            return MediaMetadata.model_validate(
                {"number": "ABC-123", "title": "T", "release": "2020-01-01", "runtime": 120, "tags": self.tags}
            )

    @pytest.mark.parametrize(
        ("attr_row", "second", "expected", "source", "nfo_snapshot"),
        [
            # 首站的标签按库里的映射行全是属性词: 收敛后一个不剩, 换字段链上下一个站
            (True, ["寝取", "高清"], ["NTR"], "javbus", False),
            # 库里存着旧 NFO 快照 (兜底在 metadata 的深拷贝上做): 换站的来源照样写进库
            (True, ["寝取", "高清"], ["NTR"], "javbus", True),
            # 下一个站也只有属性词: 一个不剩, 来源不换
            (True, ["高清", "4K"], [], "javdb", False),
            # 没有那条映射行: 首站照常
            (False, ["寝取", "高清"], ["自有写法"], "javdb", False),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_site_left_without_tags_after_canonicalizing_falls_back_along_the_chain(
        self,
        repo: Repository,
        resource_store,
        attr_row: bool,
        second: list[str],
        expected: list[str],
        source: str,
        nfo_snapshot: bool,
    ):
        """(fork) 字段链只认内置类别表里的属性词; 库里映射行判成属性的, 收敛后为空时按链换站."""
        if attr_row:
            await repo.set_genre_mapping("自有写法", GenreMappingAction.ATTR, GenreMappingOrigin.MANUAL)
        if nfo_snapshot:
            await repo.upsert_metadata("ABC-123", raw={"local_nfo": {"number": "ABC-123", "title": "T"}})
        config = _config_with(
            {ContentType.CENSORED: [SiteName.JAVDB, SiteName.JAVBUS]},
            {MetadataField.TAGS: [SiteName.JAVDB, SiteName.JAVBUS]},
        )
        factory = FakeFactory({"javdb": self._SiteTags(["自有写法", "高清"]), "javbus": self._SiteTags(second)})
        h = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config)
        media = await repo.create_media_file(library_id=1, path="/media/ABC-123.mp4")

        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="ABC-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        metadata = await repo.get_metadata_by_number("ABC-123")
        assert metadata is not None
        assert metadata.tags == expected
        assert metadata.field_sources[str(MetadataField.TAGS)] == source

    @pytest.mark.asyncio(loop_scope="function")
    async def test_translate_value_canonicalizes_tags_without_translator(self, repo: Repository, resource_store):
        h = ScrapeHandler(
            repo=repo, factory=FakeFactory({}), resource_store=resource_store, pipeline_config=HotSettings()
        )
        value, failed = await h.translate_value(MetadataField.TAGS, ["寝取", "高清", "Zzzz"])
        assert (value, failed) == (["NTR", "Zzzz"], False)


class TestScrapeTranslation:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_translator_applied_to_title(self, repo: Repository, factory, resource_store):
        """配置 translator + field_language 时, 标题被翻译后再持久化."""
        from amane.enums import Language, MetadataField

        class StubTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                return f"[{target}]{text}"

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = [MetadataField.TITLE]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=StubTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.title == "[zh_cn]Mock Title"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_translator_failure_keeps_original(self, repo: Repository, factory, resource_store):
        """translator 抛异常时降级保留原值, 刮削不失败 (失败即跳过)."""
        from amane.enums import Language, MetadataField

        class BrokenTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                raise RuntimeError("llm down")

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=BrokenTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.title == "Mock Title"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_translation_failure_logged_and_marked(self, repo: Repository, factory, resource_store):
        """翻译返回 None (LLM 失败) 且原文需要翻译时记 warning, 结果标出字段, 刮削仍成功."""
        from structlog.testing import capture_logs

        from amane.enums import Language, MetadataField

        class FailingTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                return None

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = [MetadataField.TITLE]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=FailingTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        with capture_logs() as logs:
            result = await h.handle(
                ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
            )

        assert result.success is True
        assert result.result is not None
        assert result.result.translation_failed == ["title"]
        warned = [e for e in logs if e["event"] == "plot translation failed, kept original"]
        assert warned and warned[0]["field"] == "title"
        assert warned[0]["log_level"] == "warning"
        (summary,) = [e for e in logs if e["event"] == "scrape completed with failures"]  # Q492
        assert summary["log_level"] == "warning" and summary["translation"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_offline_gate_block_logs_info_not_warning(self, repo: Repository, factory, resource_store):
        """离线重算的模型闸门拦下翻译: 记 info (needs_model), 不记 warning; 结果照样标出字段. 真实失败仍是 warning (上一个测试)."""
        from structlog.testing import capture_logs

        from amane.enums import Language, MetadataField
        from amane.llm import offline

        class GatedTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                try:
                    offline.check(f"translate:{field}")  # 与真实翻译器一致: 发请求之前过闸门
                except offline.ModelCallSkipped:
                    return
                raise AssertionError("闸门不允许时不该走到这里")

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = [MetadataField.TITLE]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=GatedTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        gate = offline.OfflineGate(allow_calls=False)
        with capture_logs() as logs, offline.offline_gate(gate):
            result = await h.handle(
                ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
            )

        assert result.success is True and result.result is not None
        assert result.result.translation_failed == ["title"]
        assert gate.needs_model == ["translate:title"]
        assert not [e for e in logs if e["event"] == "plot translation failed, kept original"]
        noted = [e for e in logs if e["event"] == "plot translation needs model, kept original"]
        assert noted and noted[0]["log_level"] == "info" and noted[0]["needs_model"] is True
        assert not [e for e in logs if e["log_level"] == "warning" and "translation" in e["event"]]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_tags_go_through_translation_table(self, repo: Repository, factory, resource_store):
        """标签按译名表翻译: 译文写进 tags 与译名表, 再次刮削命中表, 不再问翻译器; raw 仍是原文."""
        from amane.enums import Language

        class TagStub:
            def __init__(self) -> None:
                self.calls: list[tuple[str, MetadataField]] = []

            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                self.calls.append((text, field))
                return f"[{target}]{text}"

        stub = TagStub()
        config = HotSettings()
        config.scraping.field_language = {MetadataField.TAGS: Language.JP}
        config.llm.translate_fields = [MetadataField.TAGS]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=stub,
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        first = await h.handle(payload)
        second = await h.handle(payload)

        assert first.success is True and second.success is True
        assert first.result is not None
        assert first.result.translation_failed == []
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        assert metadata.tags == ["[jp]Zzzz"]
        assert metadata.raw["javdb"]["tags"] == ["Zzzz"]
        assert stub.calls == [("Zzzz", MetadataField.TAGS)]
        rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=10)
        assert [(r.source, r.translated, r.manual) for r in rows] == [("Zzzz", "[jp]Zzzz", False)]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_tag_translation_failure_marked_and_original_kept(self, repo: Repository, factory, resource_store):
        """标签翻译失败: 保留原文, 不写译名表, 结果标出 tags, 刮削仍成功."""
        from amane.enums import Language

        class FailingTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                return None

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TAGS: Language.JP}
        config.llm.translate_fields = [MetadataField.TAGS]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=FailingTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.translation_failed == ["tags"]
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None and metadata.tags == ["Zzzz"]
        assert (await repo.list_tag_translations(search=None, offset=0, limit=10))[1] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_translation_failure_reason_recorded(self, repo: Repository, factory, resource_store):
        """翻译请求连不上: 结果记下字段、原因类别与次数; 失败不阻断刮削."""
        from amane.enums import Language, MetadataField
        from amane.llm.failures import TranslationFailureKind, record_failure

        class DownTranslator:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                record_failure(field, TranslationFailureKind.UNREACHABLE)
                return

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN, MetadataField.TAGS: Language.JP}
        config.llm.translate_fields = [MetadataField.TITLE, MetadataField.TAGS]
        h = ScrapeHandler(
            repo=repo,
            factory=factory,
            resource_store=resource_store,
            pipeline_config=config,
            translator=DownTranslator(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True and result.result is not None
        assert result.result.translation_failed == ["title", "tags"]
        got = {(f.field, f.kind, f.status_code, f.count) for f in result.result.translation_failures}
        assert got == {
            ("title", TranslationFailureKind.UNREACHABLE, None, 1),
            ("tags", TranslationFailureKind.UNREACHABLE, None, 1),
        }
        dumped = result.result.model_dump(mode="json")
        assert dumped["translation_failures"][0]["kind"] == "unreachable"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_translator_off_is_not_a_failure(self, repo: Repository, factory, resource_store):
        """LLM 翻译没开 (没有翻译器): 影片保持原文, 但不算翻译失败, 结果里没有任何翻译失败记录."""
        from amane.enums import Language, MetadataField

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = [MetadataField.TITLE]
        h = ScrapeHandler(
            repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config, translator=None
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True and result.result is not None
        assert result.result.translation_failed == []
        assert result.result.translation_failures == []
        payload = result.result.model_dump(mode="json")
        assert "translation_failed" not in payload and "translation_failures" not in payload
        # 翻译器未启用: 载荷里记 translation_ran=false, 这次刮削不算补译
        assert result.result.translation_ran is False and payload["translation_ran"] is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_paused_translation_is_not_a_failure_nor_a_retranslation(
        self, repo: Repository, factory, resource_store
    ):
        """暂停翻译 (translate_fields 为空) 但翻译器还在: 刮削不报错, 外语原文不记成翻译失败, 也不算「跑过翻译」
        (否则会盖掉此前的翻译失败标记, 让影片看起来已补译)."""
        from amane.enums import Language, MetadataField

        class MustNotRun:
            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                raise AssertionError("暂停翻译时不该调用翻译器")

        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN, MetadataField.PLOT: Language.ZH_CN}
        config.llm.translate_fields = []
        h = ScrapeHandler(
            repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config, translator=MustNotRun()
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        result = await h.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )

        assert result.success is True and result.result is not None
        assert result.result.translation_failed == [] and result.result.translation_failures == []
        assert result.result.translation_ran is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unavailable_service_logs_one_summary_error(self, repo: Repository, factory, resource_store):
        """翻译服务连续不可用: 第 3 部起记一条汇总 error, 不是每部一条; 恢复后记一条 info 并清零."""
        from structlog.testing import capture_logs

        from amane.enums import Language, MetadataField
        from amane.llm.failures import TranslationFailureKind, record_failure, record_success

        class Flaky:
            up = False

            async def translate(self, text, target, field, *, use_cache=True, glossary=()):
                if self.up:
                    record_success(field)
                    return "译文"
                record_failure(field, TranslationFailureKind.HTTP_ERROR, 502)
                return None

        flaky = Flaky()
        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = [MetadataField.TITLE]
        h = ScrapeHandler(
            repo=repo, factory=factory, resource_store=resource_store, pipeline_config=config, translator=flaky
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        with capture_logs() as logs:
            for step in range(7):
                # 夹着没发出任何翻译请求的片 (这里是翻译字段为空): 不改连续计数.
                config.llm.translate_fields = [] if step in (1, 3) else [MetadataField.TITLE]
                res = await h.handle(payload)
            config.llm.translate_fields = []
            await h.handle(payload)
            assert not [e for e in logs if e["event"] == "translation service reachable again"]
            config.llm.translate_fields = [MetadataField.TITLE]
            flaky.up = True
            await h.handle(payload)

        assert res.result is not None
        assert res.result.translation_failures[0].status_code == 502
        errors = [e for e in logs if e["log_level"] == "error" and "translation service unavailable" in e["event"]]
        assert len(errors) == 1
        assert errors[0]["consecutive_scrapes"] == 3 and errors[0]["status_code"] == 502
        assert next(e for e in logs if e["event"] == "translation service reachable again")["failed_scrapes"] == 5


# --- RefreshHandler 测试 ---


class TestRefreshHandler:
    @pytest_asyncio.fixture(autouse=True)
    async def _scan_library(self, repo: Repository, tmp_path) -> None:
        """扫描的媒体库要存在 (库刚被删时扫描直接判失败)."""
        await repo.create_library(name="scan", path=str(tmp_path))

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scan_and_add_files(self, repo: Repository, tmp_path):
        """扫描目录, 注册新文件"""
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "SSIS-456.mkv").write_bytes(b"\x00" * 100)
        (tmp_path / "readme.txt").write_text("not a media file")

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path)))

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 2
        assert result.result.removed == 0
        assert result.result.scrape == 2

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("subtitle_extensions", "subtitle_text", "stored", "fact", "chinese", "outcome"),
        [
            pytest.param([".srt"], _ZH_SRT, False, True, True, "chinese", id="中文字幕: 事实与判定都真"),
            pytest.param([".srt"], _JA_SRT, True, True, False, "japanese", id="日文字幕: 事实真, 判定假"),
            pytest.param([".srt"], _ZH_JA_SRT, False, True, True, "chinese", id="中日双语: 判中文"),
            pytest.param([".srt"], None, True, False, False, "none", id="同目录无字幕"),
            pytest.param([], _ZH_SRT, True, False, False, "disabled", id="库关闭字幕发现"),
        ],
    )
    async def test_scan_syncs_external_subtitle(
        self,
        repo: Repository,
        tmp_path: Path,
        subtitle_extensions: list[str],
        subtitle_text: str | None,
        stored: bool,
        fact: bool,
        chinese: bool,
        outcome: str,
    ):
        """存量行的字幕三列只在库扫描时补齐: 迁移不回填; 存量为真而字幕是日文的, 扫描后生效值转假, 事实仍真."""
        video = tmp_path / "MIDV-771.mp4"
        video.write_bytes(b"\x00" * 100)
        if subtitle_text is not None:
            (tmp_path / "MIDV-771.srt").write_text(subtitle_text, encoding="utf-8")
        lib = await repo.create_library(
            name="t", path=str(tmp_path), write_nfo=False, subtitle_extensions=subtitle_extensions
        )
        assert lib.id is not None
        media = await repo.create_media_file(library_id=lib.id, path=str(video), has_external_subtitle=stored)
        assert media.id is not None
        assert media.chinese_subtitle is None
        assert media.has_subtitle is stored  # 没判定过: 生效值沿用旧值

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set())
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 0
        synced = await repo.get_media_file(media.id)
        assert synced is not None
        assert synced.has_external_subtitle is fact
        assert synced.chinese_subtitle is chinese
        assert synced.has_subtitle is chinese
        assert synced.subtitle_judgement is not None
        assert synced.subtitle_judgement["outcome"] == outcome

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scan_newly_registered_video_gets_the_judgement(self, repo: Repository, tmp_path: Path):
        """扫描登记新视频 (走命中里的字幕, 不重新列目录) 同样写判定记录."""
        (tmp_path / "MIDV-775.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "MIDV-775.srt").write_text(_JA_SRT, encoding="utf-8")
        lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False, subtitle_extensions=[".srt"])
        assert lib.id is not None

        await RefreshHandler(repo=repo).handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))

        media = await repo.get_media_file_by_path(str(tmp_path / "MIDV-775.mp4"))
        assert media is not None
        assert (media.has_external_subtitle, media.chinese_subtitle, media.has_subtitle) == (True, False, False)
        assert media.subtitle_judgement is not None
        assert media.subtitle_judgement["outcome"] == "japanese"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_second_scan_does_not_read_subtitles_or_write(
        self, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """字幕没变的第二次扫描: 不读字幕文件, 不写库 (updated_at 不动)."""
        (tmp_path / "MIDV-776.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "MIDV-776.srt").write_text(_ZH_SRT, encoding="utf-8")
        lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False, subtitle_extensions=[".srt"])
        assert lib.id is not None
        handler = RefreshHandler(repo=repo)
        await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
        before = await repo.get_media_file_by_path(str(tmp_path / "MIDV-776.mp4"))
        assert before is not None

        reads: list[Path] = []
        real = subtitle_judgement.judge_subtitle_file
        monkeypatch.setattr(subtitle_judgement, "judge_subtitle_file", lambda path: (reads.append(path), real(path))[1])
        await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))

        assert reads == []
        after = await repo.get_media_file_by_path(str(tmp_path / "MIDV-776.mp4"))
        assert after is not None
        assert after.subtitle_judgement == before.subtitle_judgement
        assert after.updated_at == before.updated_at

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scan_syncs_only_walked_rows(self, repo: Repository, tmp_path: Path):
        """按遍历所见回写: 范围外的行不动, 已一致的行不写库."""
        lib_root = tmp_path / "lib"
        (lib_root / "hit").mkdir(parents=True)
        (lib_root / "hit" / "MIDV-772.mp4").write_bytes(b"\x00" * 100)
        (lib_root / "kept").mkdir()
        (lib_root / "kept" / "MIDV-773.mp4").write_bytes(b"\x00" * 100)
        (lib_root / "kept" / "MIDV-773.srt").write_text(_ZH_SRT, encoding="utf-8")
        (lib_root / "outside").mkdir()
        (lib_root / "outside" / "MIDV-774.mp4").write_bytes(b"\x00" * 100)
        (lib_root / "outside" / "MIDV-774.srt").write_text(_ZH_SRT, encoding="utf-8")
        lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=False, subtitle_extensions=[".srt"])
        assert lib.id is not None
        stale = await repo.create_media_file(
            library_id=lib.id, path=str(lib_root / "hit" / "MIDV-772.mp4"), has_external_subtitle=True
        )
        kept = await repo.create_media_file(
            library_id=lib.id, path=str(lib_root / "kept" / "MIDV-773.mp4"), has_external_subtitle=True
        )
        outside = await repo.create_media_file(
            library_id=lib.id, path=str(lib_root / "outside" / "MIDV-774.mp4"), has_external_subtitle=False
        )
        assert stale.id is not None and kept.id is not None and outside.id is not None
        handler = RefreshHandler(repo=repo)
        await handler.handle(RefreshPayload(library_id=lib.id, path=str(lib_root / "kept"), scrape=set()))
        kept_before = await repo.get_media_file(kept.id)
        assert kept_before is not None

        result = await handler.handle(RefreshPayload(library_id=lib.id, path=str(lib_root / "hit"), scrape=set()))

        assert result.success is True
        synced = await repo.get_media_file(stale.id)
        assert synced is not None
        assert synced.has_external_subtitle is False
        untouched_by_scope = await repo.get_media_file(outside.id)
        assert untouched_by_scope is not None
        assert untouched_by_scope.has_external_subtitle is False
        assert untouched_by_scope.subtitle_judgement is None
        # 范围内已一致的行不写库: 写库会刷新 updated_at.
        kept_after = await repo.get_media_file(kept.id)
        assert kept_after is not None
        assert kept_after.has_external_subtitle is True
        assert kept_after.has_subtitle is True
        assert kept_after.updated_at == kept_before.updated_at

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unscoped_scan_writes_cleanup_inventory(self, repo: Repository, tmp_path: Path):
        """整库范围的入库扫描顺带产出清单: 无效文件与空目录都在里面, 面板不必再扫一次."""
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "ad.mp4").write_bytes(b"\x00" * 10)
        (tmp_path / "empty").mkdir()
        lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False, blacklist_patterns=["ad"])
        assert lib.id is not None
        store = InventoryStore()

        result = await RefreshHandler(repo=repo, inventory_store=store).handle(
            RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set())
        )

        assert result.success is True
        inventory = store.latest(lib.id, InventorySource.RULES)
        assert inventory is not None
        assert inventory.scope_path is None
        assert {entry.path.name for entry in inventory.entries} == {"ad.mp4", "empty"}
        assert [hit.path.name for hit in inventory.media_hits] == ["MIDV-123.mp4"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scoped_scan_leaves_inventory_alone(self, repo: Repository, tmp_path: Path):
        """子目录巡检不代表整库, 不覆盖面板用的清单."""
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "ad.mp4").write_bytes(b"\x00" * 10)
        lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False, blacklist_patterns=["ad"])
        assert lib.id is not None
        store = InventoryStore()

        result = await RefreshHandler(repo=repo, inventory_store=store).handle(
            RefreshPayload(library_id=lib.id, path=str(sub), scrape=set())
        )

        assert result.success is True
        assert store.latest(lib.id, InventorySource.RULES) is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_truncated_inventory_keeps_media_complete(
        self,
        repo: Repository,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        candidates_first_scandir: None,
    ):
        """清单触顶不影响入库扫描的媒体收集: add+remove 据此判定存在性, 缺项会删掉磁盘上还在的索引行."""
        for index in range(20):
            (tmp_path / f"NSFS-{index:03d}.mp4").write_bytes(b"\x00" * 100)
        for index in range(3):
            (tmp_path / f"ad-{index}.mp4").write_bytes(b"\x00" * 10)
        lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False, blacklist_patterns=["ad-"])
        assert lib.id is not None
        rows = []
        for index in range(20):
            row = await repo.create_media_file(lib.id, path=str(tmp_path / f"NSFS-{index:03d}.mp4"))
            assert row.id is not None
            rows.append(row)

        real_scan = scan_inventory

        async def small_limit(scope_dir, **kwargs):
            kwargs["limit"] = 1
            return await real_scan(scope_dir, **kwargs)

        monkeypatch.setattr("amane.handlers.refresh.scan_inventory", small_limit)

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(
                library_id=lib.id,
                path=str(tmp_path),
                scan={ScanMode.add, ScanMode.remove},
                scrape=set(),
            )
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.removed == 0
        for row in rows:
            assert await repo.get_media_file(row.id) is not None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_handle_files(self, repo: Repository, tmp_path):
        """新文件被注册; PENDING 状态的文件被刮削; SKIP 状态的文件不被刮削."""

        async def new_file(name, db: bool, status: MediaFileStatus = MediaFileStatus.PENDING):
            path = tmp_path / name
            path.write_bytes(b"\x00" * 100)
            if db:
                return await repo.create_media_file(library_id=1, path=str(path), status=status)
            return None

        await new_file("MIDV-123.mp4", db=True, status=MediaFileStatus.PENDING)  # 已注册 PENDING -> 刮削
        await new_file("MIDV-124.mp4", db=False)  # 未注册 -> 注册并刮削 (PENDING)
        await new_file("MIDV-125.mp4", db=True, status=MediaFileStatus.SKIP)  # SKIP -> 不刮削

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path)))

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1  # 仅 MIDV-124 是新文件
        assert result.result.removed == 0
        assert result.result.scrape == 2  # MIDV-123 + MIDV-124 (MIDV-125 是 SKIP 不刮削)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_recursive_scan(self, repo: Repository, tmp_path):
        """递归扫描子目录"""
        subdir = tmp_path / "season1"
        subdir.mkdir()
        (subdir / "EP01.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path), recursive=True))

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 2
        assert result.result.removed == 0
        assert result.result.scrape == 2

    @pytest.mark.asyncio(loop_scope="function")
    async def test_non_recursive_scan(self, repo: Repository, tmp_path):
        """非递归扫描不进入子目录"""
        subdir = tmp_path / "season1"
        subdir.mkdir()
        (subdir / "EP01.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path), recursive=False))

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1
        assert result.result.removed == 0
        assert result.result.scrape == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_custom_patterns(self, repo: Repository, tmp_path):
        """自定义 glob 模式过滤"""
        (tmp_path / "video.mp4").write_bytes(b"\x00" * 100)
        (tmp_path / "video.mkv").write_bytes(b"\x00" * 100)

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path), patterns=["*.mp4"]))

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1
        assert result.result.removed == 0
        assert result.result.scrape == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_blacklisted_files_skipped_and_records_removed(self, repo: Repository, tmp_path):
        """黑名单命中的文件不进扫描; ScanMode.remove 时旧记录被当作失效清除."""
        lib = await repo.create_library(name="t", path=str(tmp_path), blacklist_patterns=["广告", "(?i)ads"])
        assert lib.id is not None
        ad = tmp_path / "新片广告.mp4"
        ad.write_bytes(b"\x00" * 100)
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)
        old = await repo.create_media_file(lib.id, path=str(ad), status=MediaFileStatus.SCRAPED, metadata_id=42)
        assert old.id is not None

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(
            RefreshPayload(
                library_id=lib.id,
                path=str(tmp_path),
                scan={ScanMode.add, ScanMode.remove},
                scrape=set(),
            )
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1
        assert result.result.removed == 1
        # 旧记录已被清除; 注意 id 会被 SQLite 复用, 断言用路径而不是 id
        assert await repo.get_media_file_by_path(str(ad)) is None
        assert await repo.get_media_file_by_path(str(tmp_path / "MIDV-123.mp4")) is not None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_undersized_videos_skipped_and_records_removed(self, repo: Repository, tmp_path):
        """低于 min_file_size 的视频不进扫描; nfo 即使很小也不当视频过滤; ScanMode.remove 清旧记录."""
        lib = await repo.create_library(name="t", path=str(tmp_path), min_file_size=50)
        assert lib.id is not None
        ad = tmp_path / "ad.mp4"
        ad.write_bytes(b"tiny")
        (tmp_path / "MIDV-123.mp4").write_bytes(b"x" * 100)
        (tmp_path / "note.nfo").write_bytes(b"nfo")
        old = await repo.create_media_file(lib.id, path=str(ad), status=MediaFileStatus.SCRAPED, metadata_id=42)
        assert old.id is not None

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(
            RefreshPayload(
                library_id=lib.id,
                path=str(tmp_path),
                scan={ScanMode.add, ScanMode.remove},
                scrape=set(),
            )
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1
        assert result.result.removed == 1
        assert await repo.get_media_file_by_path(str(ad)) is None
        assert await repo.get_media_file_by_path(str(tmp_path / "MIDV-123.mp4")) is not None
        assert await repo.get_media_file_by_path(str(tmp_path / "note.nfo")) is None

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("recursive", [True, False], ids=["recursive", "nonrecursive"])
    async def test_add_and_remove_limits_deletions_to_scan_scope(
        self, repo: Repository, tmp_path: Path, recursive: bool
    ) -> None:
        scope = tmp_path / "selected"
        nested = scope / "nested"
        sibling = tmp_path / "selected-other"
        nested.mkdir(parents=True)
        sibling.mkdir()
        kept = scope / "MIDV-101.mp4"
        missing = scope / "MIDV-102.mp4"
        deep = nested / "MIDV-103.mp4"
        outside = sibling / "MIDV-104.mp4"
        kept.touch()
        outside.touch()
        library = await repo.create_library(name="t", path=str(tmp_path))
        assert library.id is not None
        metadata = await repo.upsert_metadata("MIDV-104")
        assert metadata.id is not None
        for path in (kept, missing, deep):
            await repo.create_media_file(library.id, path=str(path))
        await repo.create_media_file(
            library.id, path=str(outside), status=MediaFileStatus.SCRAPED, metadata_id=metadata.id
        )

        result = await RefreshHandler(repo).handle(
            RefreshPayload(
                library_id=library.id,
                path=str(scope),
                recursive=recursive,
                scan={ScanMode.add, ScanMode.remove},
                scrape=set(),
            )
        )

        assert result.success and result.result is not None
        assert result.result.removed == (2 if recursive else 1)
        assert await repo.get_media_file_by_path(str(kept)) is not None
        assert await repo.get_media_file_by_path(str(missing)) is None
        assert (await repo.get_media_file_by_path(str(deep)) is None) == recursive
        retained = await repo.get_media_file_by_path(str(outside))
        assert retained is not None and retained.metadata_id == metadata.id

    @pytest.mark.asyncio(loop_scope="function")
    async def test_remove_only_checks_db_paths(self, repo: Repository, tmp_path):
        """仅 remove 不对整树 glob, 对库内路径 exists: 磁盘上没有的记录删掉, 还在的保留."""
        lib = await repo.create_library(name="t", path=str(tmp_path))
        assert lib.id is not None
        keep = tmp_path / "MIDV-123.mp4"
        keep.write_bytes(b"\x00" * 100)
        await repo.create_media_file(lib.id, path=str(keep))
        gone = await repo.create_media_file(lib.id, path=str(tmp_path / "missing.mp4"))
        assert gone.id is not None

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=lib.id, path=str(tmp_path), scan={ScanMode.remove}, scrape=set())
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 0
        assert result.result.removed == 1
        assert await repo.get_media_file_by_path(str(keep)) is not None
        assert await repo.get_media_file_by_path(str(tmp_path / "missing.mp4")) is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_remove_only_keeps_nfd_file_indexed_as_nfc(self, repo: Repository, tmp_path):
        """仅 remove 用库内 NFC 判断存在时, 磁盘 NFD 文件不得当作缺失."""
        nfd = tmp_path / "\u3057\u3099.mp4"
        nfd.write_bytes(b"\x00" * 100)
        lib = await repo.create_library(name="t", path=str(tmp_path))
        assert lib.id is not None
        media = await repo.create_media_file(lib.id, path=str(nfd))
        assert media.id is not None
        assert media.path == str(tmp_path / "\u3058.mp4")

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=lib.id, path=str(tmp_path), scan={ScanMode.remove}, scrape=set())
        )
        assert result.success is True
        assert result.result is not None
        assert result.result.removed == 0
        assert await repo.get_media_file(media.id) is not None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scan_nfc_identity_does_not_add_or_remove(
        self, repo: Repository, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        """目录列出 NFD、库内已是 NFC 时, add+remove 不新增也不删除."""
        nfc = "\u3058"
        nfd = "\u3057\u3099"
        lib = await repo.create_library(name="t", path=str(tmp_path))
        assert lib.id is not None
        stored = tmp_path / f"{nfc}.mp4"
        stored.write_bytes(b"\x00" * 100)
        media = await repo.create_media_file(lib.id, path=str(stored))
        assert media.path == str(stored)

        listed = tmp_path / f"{nfd}.mp4"
        library_id = lib.id
        assert library_id is not None

        async def fake_scan(*_args: object, **_kwargs: object) -> CleanupInventory:
            return CleanupInventory(
                inventory_id="test",
                library_id=library_id,
                root=tmp_path,
                scope_path=None,
                recursive=True,
                patterns=(),
                source=InventorySource.RULES,
                created_at=datetime.now(UTC),
                media_hits=[LibraryHit(listed, LibraryFileKind.MEDIA)],
            )

        monkeypatch.setattr("amane.handlers.refresh.scan_inventory", fake_scan)
        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(
                library_id=lib.id,
                path=str(tmp_path),
                scan={ScanMode.add, ScanMode.remove},
                scrape=set(),
            )
        )
        assert result.success is True
        assert result.result is not None
        assert result.result.added == 0
        assert result.result.removed == 0
        files = await repo.list_media_files(library_id=lib.id, limit=None)
        assert [f.id for f in files] == [media.id]
        assert files[0].path == str(stored)

    @pytest.mark.parametrize(
        ("scan_modes", "scrape_statuses", "expected_scrape_tasks"),
        [
            ({ScanMode.add}, set(), 0),
            ({ScanMode.add}, {MediaFileStatus.PENDING}, 1),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_scan_mode_controls_scrape(
        self,
        repo: Repository,
        tmp_path,
        scan_modes: set[ScanMode],
        scrape_statuses: set[MediaFileStatus],
        expected_scrape_tasks: int,
    ):
        """scan + scrape 决定是否注册文件、是否派生 SCRAPE; REFRESH 不整理文件."""
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(
            RefreshPayload(
                library_id=1,
                path=str(tmp_path),
                scan=scan_modes,
                scrape=scrape_statuses,
            )
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.added == 1
        assert result.result.scrape == expected_scrape_tasks

        scrapes = [f for f in (result.followups or []) if f.task_type == TaskType.SCRAPE]
        assert len(scrapes) == expected_scrape_tasks

    @pytest.mark.asyncio(loop_scope="function")
    async def test_invalid_directory_fails(self, repo: Repository, tmp_path):
        """不存在的目录返回失败"""
        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path / "nonexistent")))

        assert result.success is False
        assert result.error is not None
        assert "不是目录" in result.error

    @pytest.mark.asyncio(loop_scope="function")
    async def test_submits_scrape_tasks_with_correct_payload(self, repo: Repository, tmp_path):
        """验证派生 SCRAPE followup payload 正确 (use_cache 透传)"""
        (tmp_path / "MIDV-123.mp4").write_bytes(b"\x00" * 100)

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(RefreshPayload(library_id=1, path=str(tmp_path), use_cache=set()))

        scrapes = [f for f in (result.followups or []) if f.task_type == TaskType.SCRAPE]
        assert len(scrapes) == 1
        assert scrapes[0].payload["number"] == "MIDV-123"
        assert scrapes[0].payload["use_cache"] == []  # 空集透传 = 全部强制刷新
        assert scrapes[0].key == f"scrape:{scrapes[0].payload['media_file_id']}"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_scrape_fanout_not_capped_by_list_page_size(self, repo: Repository, tmp_path):
        """list_media_files 默认 50 是 GET /media 分页; REFRESH fan-out 必须全量入队."""
        n = 51
        for i in range(n):
            await repo.create_media_file(
                library_id=1, path=str(tmp_path / f"MIDV-{i:03d}.mp4"), status=MediaFileStatus.PENDING
            )

        handler = RefreshHandler(repo=repo)
        result = await handler.handle(
            RefreshPayload(library_id=1, path=str(tmp_path), scan=set(), scrape={MediaFileStatus.PENDING})
        )

        assert result.success is True
        assert result.result is not None
        assert result.result.scrape == n
        scrapes = [f for f in (result.followups or []) if f.task_type == TaskType.SCRAPE]
        assert len(scrapes) == n

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("state", "dispatched"),
        [("queued", False), ("running", False), ("done", True), ("failed", True)],
    )
    async def test_scrape_fanout_skips_files_with_active_scrape(
        self, repo: Repository, tmp_path, state: str, dispatched: bool
    ):
        """同一文件已有排队或运行中的刮削时不再派发 (连续提交多个目录的扫描); 已结束的不算, 照常派发."""
        busy = await repo.create_media_file(
            library_id=1, path=str(tmp_path / "MIDV-001.mp4"), status=MediaFileStatus.PENDING
        )
        idle = await repo.create_media_file(
            library_id=1, path=str(tmp_path / "MIDV-002.mp4"), status=MediaFileStatus.PENDING
        )
        assert busy.id is not None and idle.id is not None
        task = await repo.create_task(
            TaskType.SCRAPE, ScrapePayload(media_file_id=busy.id, number="MIDV-001", content_type=ContentType.CENSORED)
        )
        assert task.id is not None
        if state != "queued":
            claimed = await repo.claim_next_task()
            assert claimed is not None and claimed.id == task.id
        if state == "done":
            assert await repo.complete_task(task.id)
        elif state == "failed":
            assert await repo.fail_task(task.id, "boom")

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=1, path=str(tmp_path), scan=set(), scrape={MediaFileStatus.PENDING})
        )

        assert result.success is True
        file_ids = {f.payload["media_file_id"] for f in (result.followups or []) if f.task_type == TaskType.SCRAPE}
        assert file_ids == ({busy.id, idle.id} if dispatched else {idle.id})
        assert result.result is not None
        assert result.result.scrape == len(file_ids)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("recursive", [True, False], ids=["recursive", "nonrecursive"])
    async def test_scrape_fanout_limited_to_scan_scope(self, repo: Repository, tmp_path: Path, recursive: bool) -> None:
        """扫描子目录只派生范围内的 SCRAPE: 同前缀兄弟与范围外待处理文件不入队."""
        scope = tmp_path / "foo"
        nested = scope / "nested"
        sibling = tmp_path / "foobar"
        nested.mkdir(parents=True)
        sibling.mkdir()
        paths = {
            "scope": scope / "MIDV-101.mp4",
            "nested": nested / "MIDV-102.mp4",
            "sibling": sibling / "MIDV-103.mp4",
            "new": scope / "MIDV-104.mp4",
            "skip": scope / "MIDV-105.mp4",
        }
        for path in paths.values():
            path.write_bytes(b"\x00" * 100)
        library = await repo.create_library(name="t", path=str(tmp_path))
        assert library.id is not None
        pending_scope = await repo.create_media_file(library.id, path=str(paths["scope"]))
        pending_nested = await repo.create_media_file(library.id, path=str(paths["nested"]))
        pending_sibling = await repo.create_media_file(library.id, path=str(paths["sibling"]))
        skipped = await repo.create_media_file(library.id, path=str(paths["skip"]), status=MediaFileStatus.SKIP)
        assert pending_scope.id is not None and pending_nested.id is not None
        assert pending_sibling.id is not None and skipped.id is not None

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=library.id, path=str(scope), recursive=recursive)
        )

        assert result.success is True
        assert result.result is not None
        new_media = await repo.get_media_file_by_path(str(paths["new"]))
        assert new_media is not None and new_media.id is not None
        expected = {pending_scope.id, new_media.id} | ({pending_nested.id} if recursive else set())
        scrapes = [f for f in (result.followups or []) if f.task_type == TaskType.SCRAPE]
        assert {f.payload["media_file_id"] for f in scrapes} == expected
        assert result.result.scrape == len(expected)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("recursive", [None, False], ids=["default-recursive", "nonrecursive"])
    async def test_scrape_fanout_library_scope(self, repo: Repository, tmp_path: Path, recursive: bool | None) -> None:
        """整库扫描仍覆盖整库, 非递归时与子目录范围同样只取直属文件."""
        nested = tmp_path / "nested"
        nested.mkdir()
        top = tmp_path / "MIDV-201.mp4"
        deep = nested / "MIDV-202.mp4"
        top.write_bytes(b"\x00" * 100)
        deep.write_bytes(b"\x00" * 100)
        library = await repo.create_library(name="t", path=str(tmp_path))
        assert library.id is not None
        top_media = await repo.create_media_file(library.id, path=str(top))
        deep_media = await repo.create_media_file(library.id, path=str(deep))
        assert top_media.id is not None and deep_media.id is not None

        result = await RefreshHandler(repo=repo).handle(
            RefreshPayload(library_id=library.id, path=str(tmp_path), recursive=recursive)
        )

        assert result.success is True
        assert result.result is not None
        expected = {top_media.id, deep_media.id} if recursive is not False else {top_media.id}
        scrapes = [f for f in (result.followups or []) if f.task_type == TaskType.SCRAPE]
        assert {f.payload["media_file_id"] for f in scrapes} == expected
        assert result.result.scrape == len(expected)


class _StillsCrawler:
    """按站点给出固定剧照; ``error`` 非空时该站以该失败上报."""

    def __init__(self, extrafanart: list[str], error: RequestError | None = None) -> None:
        self._extrafanart = extrafanart
        self._error = error

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        if self._error is not None:
            raise self._error
        return MediaMetadata(number=query.number, title="t", extrafanart=self._extrafanart)


def _stills(site: str) -> list[str]:
    return [f"https://{site}.example/still.jpg"]


def _blocked(site: str) -> RequestError:
    failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=403, message="HTTP 403")
    return RequestError(f"https://{site}.example", failure)


def _stills_handler(
    site_order: list[SiteName], crawlers: dict[str, _StillsCrawler], *, repo: Repository, resource_store: ResourceStore
) -> ScrapeHandler:
    config = _config_with(
        {ContentType.CENSORED: [SiteName.DMM, SiteName.OFFICIAL, SiteName.JAVDB, SiteName.JAVBUS]},
        {MetadataField.EXTRAFANART: site_order},
    )
    return ScrapeHandler(
        repo=repo, factory=RecordingFactory(crawlers), resource_store=resource_store, pipeline_config=config
    )


class TestStillsPriorityOnRescrape:
    """改了剧照字段优先级后重新刮削即按新顺序重算, 与是否命中站点快照、是否另有站失败无关."""

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("use_cache", "failing"),
        [
            (None, None),
            (None, SiteName.DMM),
            (set(), None),
            (set(), SiteName.DMM),
            ({CacheKind.trans}, SiteName.DMM),
        ],
        ids=[
            "cached_no_failure",
            "cached_dmm_blocked",
            "forced_no_failure",
            "forced_dmm_blocked",
            "trans_only_cache_dmm_blocked",
        ],
    )
    async def test_first_still_follows_current_priority(
        self, repo: Repository, resource_store, use_cache: set[CacheKind] | None, failing: SiteName | None
    ):
        crawlers = {"dmm": _StillsCrawler(_stills("dmm")), "official": _StillsCrawler(_stills("official"))}
        await _stills_handler([SiteName.DMM], crawlers, repo=repo, resource_store=resource_store).handle(
            ScrapePayload(number="IPZZ-003", content_type=ContentType.CENSORED)
        )

        entry = await repo.get_metadata_by_number("IPZZ-003")
        assert entry is not None
        assert entry.extrafanart == _stills("dmm")

        if failing is not None:
            crawlers[str(failing)] = _StillsCrawler([], _blocked(str(failing)))
        payload = ScrapePayload(number="IPZZ-003", content_type=ContentType.CENSORED)
        if use_cache is not None:
            payload.use_cache = use_cache
        await _stills_handler([SiteName.OFFICIAL], crawlers, repo=repo, resource_store=resource_store).handle(payload)

        reloaded = await repo.get_metadata_by_number("IPZZ-003")
        assert reloaded is not None
        assert reloaded.extrafanart == _stills("official")

    @pytest.mark.asyncio(loop_scope="function")
    async def test_priority_without_new_data_keeps_previous_site(self, repo: Repository, resource_store):
        """新首站在本次刮削没有剧照时不能凭空清空: 聚合只收有值的站点, 旧站排到次位."""
        crawlers = {"dmm": _StillsCrawler(_stills("dmm")), "official": _StillsCrawler([])}
        await _stills_handler([SiteName.DMM], crawlers, repo=repo, resource_store=resource_store).handle(
            ScrapePayload(number="IPZZ-003", content_type=ContentType.CENSORED)
        )
        await _stills_handler([SiteName.OFFICIAL], crawlers, repo=repo, resource_store=resource_store).handle(
            ScrapePayload(number="IPZZ-003", content_type=ContentType.CENSORED)
        )

        reloaded = await repo.get_metadata_by_number("IPZZ-003")
        assert reloaded is not None
        assert list(reloaded.extrafanart_urls) == ["dmm"]
        assert reloaded.extrafanart == _stills("dmm")


class _MaskedCrawler(MockCrawler):
    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "MIDV-123", "title": "痴●電車で女子●生と", "plot": "強●魔に狙われた", "actors": ["Actor A"]}
        )


def _scores_for(question, scores: dict[str, float]) -> dict[str, float]:
    """假裁决器的答案: 候选里有 ``scores`` 里的字 (女子●生) 就照它; 否则 (痴● 的参考字「漢」) 给唯一候选高分."""
    return scores if set(question.options) & set(scores) else {question.options[0]: 0.95}


def _unmask_handler(repo, resource_store, **unmask: bool) -> ScrapeHandler:
    config = HotSettings()
    config.unmask = config.unmask.model_copy(update=unmask)
    return ScrapeHandler(
        repo=repo,
        factory=FakeFactory({"javdb": _MaskedCrawler()}),
        resource_store=resource_store,
        pipeline_config=config,
    )


class _TagsCrawler:
    def __init__(self, tags: list[str]) -> None:
        self._tags = tags

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        return MediaMetadata(number=query.number, title="t", tags=self._tags)


class TestScrapeUnmask:
    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("tags_on", [True, False])
    async def test_restores_censored_tags(self, repo: Repository, resource_store, tags_on: bool):
        """DMM 删掉的类别: 片商官网给了就补上, 只有一个第三方收录站给的不补、记待审 (分级记 archive_single, 用户 12-30 Q500); 关闭时不补、不留记录."""
        config = HotSettings()
        config.unmask = config.unmask.model_copy(update={"tags": tags_on})
        # 标签取自路由里第一个有值的站: 固定 dmm 在前.
        config.scraping.content_routes[ContentType.CENSORED] = ["dmm", "official", "javbus"]
        crawlers = {
            "dmm": _TagsCrawler(["巨乳"]),
            "official": _TagsCrawler(["レイプ", "巨乳"]),
            "javbus": _TagsCrawler(["痴漢"]),
        }
        h = ScrapeHandler(
            repo=repo, factory=FakeFactory(crawlers), resource_store=resource_store, pipeline_config=config
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert meta.field_sources["tags"] == "dmm"
        rows = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TAGS]
        if not tags_on:
            assert rows == [] and len(meta.tags) == 1
            return
        [row] = rows
        assert (row.original, row.restored, row.pending) == ("巨乳", "巨乳\nレイプ", 1)
        assert [(i["code"], i["status"], i["grade"]) for i in row.spans] == [
            ("ne", "applied", "maker"),
            ("arkq", "review", "archive_single"),
        ]
        assert len(meta.tags) == 2

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("enabled", "title", "plot", "records"),
        [
            # 词表唯一 / 规则选出的字只作参考交大模型判 (用户 12-30, Q406): 没有大模型时值里仍是打码, 记录里待审并带建议字.
            (True, "痴●電車で女子●生と", "強●魔に狙われた", {"title": 2, "plot": 1}),
            (False, "痴●電車で女子●生と", "強●魔に狙われた", {}),
        ],
    )
    async def test_restores_and_records(
        self, repo: Repository, resource_store, enabled: bool, title: str, plot: str, records: dict[str, int]
    ):
        """开启时还原标题与简介原文并按字段记下依据 (待审处数); 关闭时原样入库、不留记录."""
        h = _unmask_handler(repo, resource_store, enabled=enabled)
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert (meta.title, meta.plot) == (title, plot)
        rows = await repo.list_unmask_records(meta.id)
        assert {str(r.field): r.pending for r in rows} == records
        if enabled:
            [title_row] = [r for r in rows if r.field is MetadataField.TITLE]
            assert title_row.original == "痴●電車で女子●生と"
            assert [s["status"] for s in title_row.spans] == ["review", "review"]
            assert [s["suggestion"] for s in title_row.spans] == ["漢", "校"]
            assert [s["fill"] for s in title_row.spans] == [None, None]

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("scores", "title", "pending", "method"),
        [
            ({"校": 0.9}, "痴漢電車で女子校生と", 0, "llm"),
            ({"中": 0.1, "校": 0.5}, "痴漢電車で女子校生と", 0, "llm"),
            ({"校": 0.9, "高": 0.9}, "痴漢電車で女子●生と", 1, None),
        ],
    )
    async def test_llm_adjudicates_ambiguous_masks(
        self, repo: Repository, resource_store, scores: dict[str, float], title: str, pending: int, method: str | None
    ):
        """规则与证据定不下的「女子●生」(中/校/高) 问大模型: 按各候选的把握度定 (``unmask_llm.pick``), 记 method=llm、把握度与理由; 两个以上达门槛仍待审."""

        class _Asker:
            asked = 0

            async def adjudicate_unmask(self, number, title, questions):
                _Asker.asked += 1
                return {q.id: UnmaskRuling(id=q.id, scores=_scores_for(q, scores), reason="制服") for q in questions}

            async def adjudicate(self, number, conflicts):
                return {}

        config = HotSettings()
        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": _MaskedCrawler()}),
            resource_store=resource_store,
            pipeline_config=config,
            adjudicator=_Asker(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert meta.title == title and _Asker.asked == 1
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TITLE]
        assert row.pending == pending
        last = row.spans[-1]
        assert last["method"] == method
        if method:
            assert last["confidence"] == scores["校"] and "制服" in last["reason"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_filled_mask_stays_when_the_rules_stop_filling_it(
        self, repo: Repository, resource_store, monkeypatch: pytest.MonkeyPatch
    ):
        """(fork) 库里已经填好的处, 规则改了不再填它时也不退回打码, 取值与记录都不变."""
        from dataclasses import replace

        from amane.aggregate import unmask

        class _Asker:
            async def adjudicate_unmask(self, number, title, questions):
                # 只答词表唯一的「痴●」(参考字漢); 女子●生 不答, 仍待审
                return {q.id: UnmaskRuling(id=q.id, scores={"漢": 0.95}) for q in questions if q.options == ("漢",)}

            async def adjudicate(self, number, conflicts):
                return {}

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": _MaskedCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            adjudicator=_Asker(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await h.handle(payload)

        lexicon = unmask.load_lexicon()
        narrower = replace(lexicon, words=tuple(w for w in lexicon.words if "痴漢" not in w[0]))
        assert unmask.unmask_text("痴●電車で", {}, unmask.UnmaskOptions(), narrower)[0] == "痴●電車で"
        monkeypatch.setattr(unmask, "load_lexicon", lambda: narrower)
        await h.handle(payload)

        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert meta.title == "痴漢電車で女子●生と"
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TITLE]
        assert [s["status"] for s in row.spans] == ["applied", "review"]
        assert row.spans[0]["method"] == "llm"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_llm_unmask_answer_is_reused_on_rescrape(self, repo: Repository, resource_store):
        """大模型定过的打码处 (同原文、同一处、选的字仍在候选里) 重刮时沿用上次答案, 不再重问, 取值与记录保持一致."""

        class _Asker:
            asked = 0

            async def adjudicate_unmask(self, number, title, questions):
                _Asker.asked += 1
                return {
                    q.id: UnmaskRuling(id=q.id, scores=_scores_for(q, {"校": 0.9}), reason="制服") for q in questions
                }

            async def adjudicate(self, number, conflicts):
                return {}

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": _MaskedCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            adjudicator=_Asker(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await h.handle(payload)
        await h.handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert meta.title == "痴漢電車で女子校生と" and _Asker.asked == 1  # 第二次没有再问
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TITLE]
        last = row.spans[-1]
        assert last["method"] == "llm" and last["confidence"] == 0.9 and "制服" in last["reason"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_llm_filled_mask_returns_to_review_when_rejudged_with_two_high_scores(
        self, repo: Repository, resource_store
    ):
        """(fork) 模型填好的处, 强制重新裁决时两个候选都达到门槛: 退回打码进待审并记下各候选的分, 之后重刮不再填回去."""

        class _Asker:
            def __init__(self) -> None:
                self.scores: dict[str, float] = {"校": 0.9}

            async def adjudicate_unmask(self, number, title, questions):
                return {q.id: UnmaskRuling(id=q.id, scores=_scores_for(q, self.scores)) for q in questions}

            async def adjudicate(self, number, conflicts):
                return {}

        asker = _Asker()
        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": _MaskedCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            adjudicator=asker,
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await h.handle(payload)
        asker.scores = {"校": 0.9, "高": 0.9}
        for step in (payload.model_copy(update={"readjudicate": True}), payload):
            await h.handle(step)
            meta = await repo.get_metadata_by_number("MIDV-123")
            assert meta is not None and meta.id is not None
            assert meta.title == "痴漢電車で女子●生と"
            [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TITLE]
            assert row.pending == 1 and row.spans[-1]["fill"] is None
            assert row.spans[-1]["scores"] == {"校": 0.9, "高": 0.9}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_failed_adjudication_request_still_counts_as_needing_the_model(
        self, repo: Repository, resource_store
    ):
        """(fork) 裁决请求没成: 离线重算里记下仍要模型, 自动补算才会再试."""
        from amane.llm.offline import OfflineGate, offline_gate

        class _Down:
            async def adjudicate_unmask(self, number, title, questions):
                raise RuntimeError("down")

            async def adjudicate(self, number, conflicts):
                return {}

        h = ScrapeHandler(
            repo=repo,
            factory=FakeFactory({"javdb": _MaskedCrawler()}),
            resource_store=resource_store,
            pipeline_config=HotSettings(),
            adjudicator=_Down(),
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")

        with offline_gate(OfflineGate(allow_calls=True)) as gate:
            await h.handle(ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED))

        assert "adjudicate:unmask" in gate.needs_model

    @pytest.mark.asyncio(loop_scope="function")
    async def test_carried_old_fill_without_a_model_still_counts_as_needing_it(self, handler):
        """(Q406 第二轮复核 D) 没配裁决模型时, 沿用着旧参考字的处也记「需要模型」, 以后配上了自动补算才挑得到."""
        from amane.aggregate.unmask import FieldUnmask, UnmaskMethod, UnmaskOptions, UnmaskStatus, unmask_text
        from amane.aggregate.unmask_word import keep_filled
        from amane.llm.offline import OfflineGate, offline_gate

        value = "痴●電車"
        restored, spans = unmask_text(value, {}, UnmaskOptions())
        fresh = [FieldUnmask(field=MetadataField.TITLE, original=value, restored=restored, spans=spans)]
        filled = spans[0].model_copy(
            update={"status": UnmaskStatus.APPLIED, "fill": "漢", "method": UnmaskMethod.LEXICON}
        )
        prior = [FieldUnmask(field=MetadataField.TITLE, original=value, restored="痴漢電車", spans=[filled])]
        carried = keep_filled(fresh, prior, {})
        assert carried[0].restored == "痴漢電車"

        with offline_gate(OfflineGate(allow_calls=True)) as gate:
            await handler._llm_unmask(None, carried, HotSettings(), "MIDV-123", fresh=fresh)

        assert "adjudicate:unmask" in gate.needs_model

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rescrape_replaces_records_and_skips_locked(self, repo: Repository, resource_store):
        """重刮后当前记录换成这次的判定; 锁定字段库里仍是旧值, 不留它的记录; 关闭后当前记录全部取代."""
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await _unmask_handler(repo, resource_store).handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        await repo.set_metadata_locks(meta.id, [MetadataField.TITLE])

        await _unmask_handler(repo, resource_store).handle(payload)
        assert [r.field for r in await repo.list_unmask_records(meta.id)] == [MetadataField.PLOT]

        await _unmask_handler(repo, resource_store, enabled=False).handle(payload)
        assert await repo.list_unmask_records(meta.id) == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_manual_decision_applies_on_rescrape(self, repo: Repository, resource_store):
        """人工判定 (第二层) 存着, 重刮时套进还原: 待审那处按人工填的字, 记录里标人工审定; 撤销后回到自动判定."""
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await _unmask_handler(repo, resource_store).handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        decision = UnmaskDecisionInput(
            field=MetadataField.TITLE,
            original_sha256=original_sha256("痴●電車で女子●生と"),
            start=7,
            masked="●",
            action=UnmaskDecisionAction.FILL,
            fill="校",
        )
        await repo.record_unmask_decisions(meta.id, [decision])

        await _unmask_handler(repo, resource_store).handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None and meta.title == "痴●電車で女子校生と"
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TITLE]
        assert row.pending == 1  # 痴● 的词表唯一字只作参考, 待大模型判
        assert [(s["status"], s["method"]) for s in row.spans] == [("review", "lexicon"), ("applied", "manual")]

        await repo.record_unmask_decisions(meta.id, [dataclasses.replace(decision, action=None, fill=None)])
        await _unmask_handler(repo, resource_store).handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.title == "痴●電車で女子●生と"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_tag_exclude_sources_and_skip_decision(self, repo: Repository, resource_store):
        """设置里不采信的来源只靠它给的类别不补; 人工定为不补的类别也不补、记为人工."""
        config = HotSettings()
        config.unmask = config.unmask.model_copy(update={"tag_exclude_sources": [SiteName.JAVBUS]})
        config.scraping.content_routes[ContentType.CENSORED] = ["dmm", "official", "javbus"]
        crawlers = {
            "dmm": _TagsCrawler(["巨乳"]),
            "official": _TagsCrawler(["レイプ", "巨乳"]),
            "javbus": _TagsCrawler(["痴漢"]),
        }
        h = ScrapeHandler(
            repo=repo, factory=FakeFactory(crawlers), resource_store=resource_store, pipeline_config=config
        )
        media = await repo.create_media_file(library_id=1, path="/media/MIDV-123.mp4")
        payload = ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        await h.handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TAGS]
        assert [i["code"] for i in row.spans] == ["ne"]

        await repo.record_unmask_decisions(
            meta.id,
            [
                UnmaskDecisionInput(
                    field=MetadataField.TAGS,
                    original_sha256="",
                    start=-1,
                    masked="ne",
                    action=UnmaskDecisionAction.SKIP_CATEGORY,
                )
            ],
        )
        await h.handle(payload)
        meta = await repo.get_metadata_by_number("MIDV-123")
        assert meta is not None and meta.id is not None
        assert len(meta.tags) == 1
        [row] = [r for r in await repo.list_unmask_records(meta.id) if r.field is MetadataField.TAGS]
        assert [(i["code"], i["status"], i["manual"]) for i in row.spans] == [("ne", "kept", True)]


def test_failed_site_reasons_names_the_cause_of_each_site() -> None:
    """Q492: 任务结束的汇总 WARNING 写每个失败站点的原因."""
    rows = [
        SiteOutcomeRecord(site="a", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.HTTP_ERROR, http_status=503),
        SiteOutcomeRecord(site="b", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.TIMEOUT),
    ]
    assert failed_site_reasons(["a", "b", "c"], rows) == {"a": "http_error 503", "b": "timeout", "c": "unknown"}
