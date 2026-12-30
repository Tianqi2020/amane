"""集成: 假爬虫跑一次刮削, sources.db 有快照、页面和观测记录; 缓存模式再刮不新增快照; 第二层引用的哈希都找得到."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.crawlers.http import capture_detail, capture_response
from amane.crawlers.models import MediaMetadata, SearchHint
from amane.db import raw_archive
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_module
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
    repo: Repository,
    resource_store: ResourceStore,
    stores: tuple[SourcesStore, LineageStore],
    javdb_always_requested: None,  # javdb 默认按需且触发原因补不了就不请求; 这里要它照常当主来源请求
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


@pytest.mark.asyncio
async def test_same_number_film_split_off_later_keeps_the_first_films_snapshots(
    repo: Repository,
    resource_store: ResourceStore,
    stores: tuple[SourcesStore, LineageStore],
    javdb_always_requested: None,
) -> None:
    """(Q411) 走真实流程: 首刮时条目还没建; 之后拆出的同号片在同一页抓到别的内容, 两部各读各的."""
    sources, _ = stores
    data = {site: with_extras(yonaka(), site) for site in (DMM, BUS, DB)}
    handler, factory, media = await _handler(repo, resource_store, data)

    async def scrape(**kw: Any) -> None:
        await handler.handle(
            ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED, **kw)
        )

    await scrape()
    first = await repo.get_metadata_by_number(NUMBER, "")
    assert first is not None and first.id is not None
    conn = await sources.connection()
    assert {r["metadata_id"] for r in await ao.history_rows(conn, "snapshots")} == {first.id}
    titles = {k: v["title"] for k, v in (await sources.current_movie_raw(first.id, NUMBER, by_number=False)).items()}

    other = await repo.upsert_metadata(NUMBER, variant="2009", title="另一部")
    assert other.id is not None
    for crawler in factory.crawlers.values():
        if crawler.meta is not None:
            # 发行年份要与 variant 给的线索一致, 否则按「与线索对不上」只记尝试
            update = {
                "title": "另一部的标题",
                "release": "2009-06-01",
                "release_digital": None,
                "release_physical": None,
            }
            crawler.meta = crawler.meta.model_copy(update=update)
    await scrape(variant="2009")

    kept = await sources.current_movie_raw(first.id, NUMBER, by_number=False)
    assert {k: v["title"] for k, v in kept.items()} == titles
    theirs = await sources.current_movie_raw(other.id, NUMBER, by_number=False)
    assert set(theirs) == set(titles) and {v["title"] for v in theirs.values()} == {"另一部的标题"}


# ---------------------------------------------------------------- M2: 任务级观测收集器


class _TitleShifter(_PageCrawler):
    """第二次请求起返回不同标题, 窄化重聚合的快照因此与主聚合的不同."""

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        meta = self.meta
        if meta is not None and self.calls >= 1:
            self.meta = meta.model_copy(update={"title": f"{meta.title}-第{self.calls + 1}次"})
        try:
            return await super().fetch(query, options)
        finally:
            self.meta = meta


async def _handler(repo, resource_store, data, **kw):
    factory = _Factory(data)
    handler = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=_config(), **kw)
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    return handler, factory, media


@pytest.mark.asyncio
async def test_m2_all_sites_failing_still_records_attempts(
    repo: Repository,
    resource_store: ResourceStore,
    stores: tuple[SourcesStore, LineageStore],
    javdb_always_requested: None,  # javdb 默认按需 (没触发就没请求, 也不记尝试); 这里要它照常当主来源请求
) -> None:
    sources, _ = stores
    handler, _factory, media = await _handler(repo, resource_store, {DMM: None, BUS: None, DB: None, MISSING: None})
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert not result.success  # 全部失败 (提前返回)
    conn = await sources.connection()
    attempts = await ao.history_rows(conn, "fetch_attempts")
    assert {a["site_key"] for a in attempts} == {DMM, BUS, DB, MISSING}
    assert all(a["outcome"] == "miss" and a["subject_key"] == NUMBER for a in attempts)
    assert len(await ao.history_rows(conn, "page_fetches")) == 4


@pytest.mark.asyncio
async def test_m2_first_layer_is_written_before_post_aggregate_steps_can_fail(
    repo: Repository, resource_store: ResourceStore, stores: tuple[SourcesStore, LineageStore], monkeypatch
) -> None:
    sources, _ = stores
    data = {site: with_extras(yonaka(), site) for site in (DMM, BUS)}
    handler, _factory, media = await _handler(repo, resource_store, data)

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("translate exploded")

    monkeypatch.setattr(ScrapeHandler, "_release_stale_locks", boom)  # 翻译步之后、写库之前的步骤
    with pytest.raises(RuntimeError, match="exploded"):
        await handler.handle(ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED))
    snaps = await ao.history_rows(await sources.connection(), "snapshots")
    assert {s["site_key"] for s in snaps} == {DMM, BUS}


@pytest.mark.asyncio
async def test_m2_local_nfo_fallback_keeps_the_failed_sites_attempts(
    repo: Repository, resource_store: ResourceStore, stores: tuple[SourcesStore, LineageStore], monkeypatch
) -> None:

    sources, _ = stores
    nfo = with_extras(yonaka(), "local_nfo")
    handler, factory, media = await _handler(repo, resource_store, {DMM: None, BUS: None, "local_nfo": nfo})
    factory.crawlers.pop(DB, None)

    async def identify(self: Any, payload: Any, file: Any) -> Any:
        return scrape_module._Identified(variant="", hint=SearchHint(year=2020), ambiguous=False)

    monkeypatch.setattr(ScrapeHandler, "_identify", identify)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success
    conn = await sources.connection()
    attempts = await ao.history_rows(conn, "fetch_attempts")
    assert {a["site_key"] for a in attempts} >= {DMM, BUS}  # 兜底前主聚合的失败尝试没丢
    assert {s["site_key"] for s in await ao.history_rows(conn, "snapshots")} == {"local_nfo"}
    # 名单只来自旧 NFO: 不写入 (留空), 标「演员不详」, 不留待审行 (用户 12-17 定)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None and not meta.actors
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert [r.review for r in rows if str(r.review.field) == "actors"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("legacy import exploded"), asyncio.CancelledError()])
async def test_first_layer_is_still_written_when_legacy_import_fails_or_is_cancelled(
    failure: BaseException,
    repo: Repository,
    resource_store: ResourceStore,
    stores: tuple[SourcesStore, LineageStore],
    monkeypatch,
) -> None:
    """第 2 轮建议 1: 主聚合之后、第一层写入之前 (旧 NFO 导入) 出异常或被取消, 已收集的观测照写."""
    sources, _ = stores
    handler, _factory, media = await _handler(repo, resource_store, {DMM: with_extras(yonaka(), DMM)})

    async def explode(self: Any, number: Any, path: Any, result: Any, **kw: Any) -> str:
        raise failure

    monkeypatch.setattr(ScrapeHandler, "_import_legacy_nfo", explode)
    with pytest.raises(type(failure)):
        await handler.handle(
            ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED, legacy_nfo=True)
        )
    rows = await ao.history_rows(await sources.connection(), "snapshots", {"site_key": DMM})
    assert len(rows) == 1  # (A1) 窄化已删: 只有主聚合那一份, 照写


@pytest.mark.asyncio
async def test_local_nfo_fallback_that_finds_nothing_still_records_its_own_attempt(
    repo: Repository, resource_store: ResourceStore, stores: tuple[SourcesStore, LineageStore], monkeypatch
) -> None:
    """第 2 轮建议 1: 旧 NFO 兜底也没取到数据直接返回时, 兜底那次的尝试 (local_nfo 的 miss) 也记进来源库."""
    sources, _ = stores
    handler, _factory, media = await _handler(repo, resource_store, {DMM: None, BUS: None, "local_nfo": None})

    async def identify(self: Any, payload: Any, file: Any) -> Any:
        return scrape_module._Identified(variant="", hint=SearchHint(year=2020), ambiguous=False)

    monkeypatch.setattr(ScrapeHandler, "_identify", identify)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert not result.success
    attempts = await ao.history_rows(await sources.connection(), "fetch_attempts")
    assert {a["site_key"] for a in attempts} >= {DMM, BUS, "local_nfo"}


def test_layer_hash_check_warns_only_when_the_two_layers_disagree(monkeypatch: pytest.MonkeyPatch) -> None:
    """建议 9: 第一层写下的快照哈希与第二层 (meta.raw) 同站快照对不上时记 warning, 一致 (含只差标记键) 时不吭声."""

    warnings: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        scrape_module,
        "current",
        lambda: SimpleNamespace(warning=lambda msg, **kw: warnings.append((msg, kw))),
    )
    snap = {"title": "t", "number": NUMBER}
    meta = SimpleNamespace(
        raw={"dmm": {**snap, "_stale": True}, "javbus": {"title": "changed"}, "other": "not a snapshot"}
    )
    hashes = {
        "dmm": raw_archive.payload_sha256(snap),
        "javbus": raw_archive.payload_sha256({"title": "t"}),
        "gone": "x",
    }
    ScrapeHandler._check_layer_hashes(hashes, meta, NUMBER)  # type: ignore[arg-type]
    assert warnings == [("sources and lineage snapshot hashes differ", {"number": NUMBER, "sites": ["javbus"]})]
    warnings.clear()
    ScrapeHandler._check_layer_hashes({"dmm": hashes["dmm"]}, meta, NUMBER)  # type: ignore[arg-type]
    assert warnings == []


@pytest.mark.asyncio
async def test_on_demand_site_requested_when_everything_failed_writes_attempt(
    repo: Repository, resource_store: ResourceStore, stores: tuple[SourcesStore, LineageStore]
) -> None:
    """默认配置下 javdb 按需: 全部失败 (主链没有任何结果) 时第三段照常请求它 (没有参照时由兜底结果互相印证) -> 第一层 fetch_attempts 里有 javdb."""
    sources, _ = stores
    handler, _factory, media = await _handler(repo, resource_store, {DMM: None, BUS: None, DB: None, MISSING: None})
    await handler.handle(ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED))
    attempts = await ao.history_rows(await sources.connection(), "fetch_attempts")
    assert DB in {a["site_key"] for a in attempts}


class _SearchPageCrawler(_PageCrawler):
    """先发一次搜索请求 (``capture_detail`` 之外), 再按有没有数据决定要不要取详情页."""

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        capture_response(
            method="GET",
            url=f"https://{self.site}.test/search?q={query.number}",
            http_status=200,
            content_type="text/html",
            body=f"<html>search {self.site}</html>".encode(),
        )
        if self.meta is None:
            return None
        return await super().fetch(query, options)


@pytest.mark.asyncio
async def test_miss_keeps_search_pages_but_hit_does_not(
    repo: Repository,
    resource_store: ResourceStore,
    stores: tuple[SourcesStore, LineageStore],
    javdb_always_requested: None,  # javdb 默认按需且触发原因补不了就不请求; 这里要它照常当主来源请求
) -> None:
    """没找到的站把搜索请求 (网址、状态码、页面) 记进 ``fetch_attempts`` / ``page_fetches``; 命中的站只有详情页."""
    sources, _ = stores
    data: dict[str, MediaMetadata | None] = {site: with_extras(yonaka(), site) for site in (DMM, BUS, DB)}
    data[MISSING] = None
    factory = _Factory({})
    crawlers: dict[str, _PageCrawler] = {site: _SearchPageCrawler(site, meta) for site, meta in data.items()}
    factory.crawlers = crawlers
    handler = ScrapeHandler(repo=repo, factory=factory, resource_store=resource_store, pipeline_config=_config())
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success

    conn = await sources.connection()
    attempts = await ao.history_rows(conn, "fetch_attempts")
    assert [(a["site_key"], a["outcome"]) for a in attempts] == [(MISSING, "miss")]
    fetches = await ao.history_rows(conn, "page_fetches")
    by_attempt = [f for f in fetches if f["attempt_id"] == attempts[0]["id"]]
    assert [(f["url"], f["http_status"]) for f in by_attempt] == [(f"https://{MISSING}.test/search?q={NUMBER}", 200)]
    assert by_attempt[0]["page_sha256"]
    assert json.loads(attempts[0]["page_shas"]) == [by_attempt[0]["page_sha256"]]
    # 命中的站: 页面只有详情页, 没有搜索页
    assert sorted(f["url"] for f in fetches if f["snapshot_id"] is not None) == sorted(
        f"https://{site}.test/{NUMBER}" for site in (DMM, BUS, DB)
    )
