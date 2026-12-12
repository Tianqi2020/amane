"""集成: 假爬虫跑一次刮削, sources.db 有快照、页面和观测记录; 缓存模式再刮不新增快照; 第二层引用的哈希都找得到."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.crawlers.http import capture_detail
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind
from amane.lineage import append_only as ao
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.parsing import ContentType
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.aggregate.moon_data import with_extras, yonaka
from tests.media.test_pipeline import FakeClient  # noqa: F401  (fixture 依赖)

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS, DB, MISSING = "dmm", "javbus", "javdb", "heyzo"
NUMBER = "MOON-003"


class _PageCrawler:
    def __init__(self, site: str, meta: MediaMetadata | None) -> None:
        self.site, self.meta, self.calls = site, meta, 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.calls += 1
        with capture_detail() as cap:
            cap(
                method="GET",
                url=f"https://{self.site}.test/{query.number}",
                final_url=None,
                http_status=200 if self.meta else 404,
                content_type="text/html",
                body=f"<html>{self.site}</html>".encode(),
                rendered=False,
            )
            return self.meta


class _Factory:
    def __init__(self, data: dict[str, MediaMetadata | None]) -> None:
        self.crawlers = {site: _PageCrawler(site, meta) for site, meta in data.items()}

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self.crawlers[name] for name in names if name in self.crawlers}


def _config() -> HotSettings:
    cfg = HotSettings()
    cfg.scraping.content_routes = {ContentType.CENSORED: [DMM, BUS, DB, MISSING]}
    return cfg


@pytest_asyncio.fixture
async def stores(tmp_path: Path) -> AsyncGenerator[tuple[SourcesStore, LineageStore]]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    lineage = LineageStore(tmp_path / "lineage.db")
    sources_runtime.set_store(sources)
    lineage_runtime.set_store(lineage)
    yield sources, lineage
    sources_runtime.set_store(None)
    lineage_runtime.set_store(None)
    await sources.close()
    await pages.close()
    await lineage.close()


@pytest.mark.asyncio
async def test_scrape_writes_sources_and_second_layer_hashes_resolve(
    repo: Repository, resource_store: ResourceStore, stores: tuple[SourcesStore, LineageStore]
) -> None:
    sources, lineage = stores
    data: dict[str, MediaMetadata | None] = {
        site: with_extras(yonaka(), site).model_copy(update={"trailer_urls": [f"http://{site}/v.mp4"]})
        for site in (DMM, BUS, DB)
    }
    data[MISSING] = None
    factory = _Factory(data)
    handler = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=_config())
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)

    async def scrape(**kw: Any) -> None:
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED, **kw)
        )
        assert result.success

    await scrape()
    conn = await sources.connection()
    snaps = await ao.history_rows(conn, "snapshots")
    assert {s["site_key"] for s in snaps} == {DMM, BUS, DB}
    assert all(
        s["subject_kind"] == "movie" and s["subject_key"] == NUMBER and s["superseded_by"] is None for s in snaps
    )
    assert all(s["task_id"] is None or isinstance(s["task_id"], int) for s in snaps)
    fetches = await ao.history_rows(conn, "page_fetches")
    assert len(fetches) == 4  # 三个快照各一页 + 没找到的站一页
    attempts = await ao.history_rows(conn, "fetch_attempts")
    assert [(a["site_key"], a["outcome"], a["http_status"]) for a in attempts] == [(MISSING, "miss", 404)]
    assert fetches[0]["page_sha256"]

    # 第二层引用的每个 payload_sha256 都能在来源库找到
    known = {s["payload_sha256"] for s in snaps}
    values = await lineage.rows("field_values", {"number": NUMBER})
    verdicts = await lineage.rows("identity_site_verdicts", {"number": NUMBER})
    cited = {r["payload_sha256"] for r in (*values, *verdicts) if r["payload_sha256"]}
    assert cited and cited <= known

    # 缓存模式再刮一次: 只用库里快照, 不请求、不新增快照 (没取到的站会再请求一次, 记一条尝试)
    calls = {site: c.calls for site, c in factory.crawlers.items()}
    await scrape(use_cache={CacheKind.metadata, CacheKind.trans})
    assert {s: c.calls for s, c in factory.crawlers.items() if s != MISSING} == {
        s: n for s, n in calls.items() if s != MISSING
    }
    assert len(await ao.history_rows(conn, "snapshots")) == 3
    assert len(await ao.history_rows(conn, "snapshot_seen")) == 0

    # 不用缓存重刮: 站点内容没变 -> 只写 seen, 快照数不变
    await scrape(use_cache={CacheKind.trans})
    assert len(await ao.history_rows(conn, "snapshots")) == 3
    assert len(await ao.history_rows(conn, "snapshot_seen")) == 3
    values = await lineage.rows("field_values", {"number": NUMBER})
    assert {r["payload_sha256"] for r in values if r["payload_sha256"]} <= known
