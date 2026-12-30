"""端到端: 真实 aggregate + ScrapeHandler + 第二层存储; 每张图、预告、评分、外部 ID、剧照的来源与来源站判定都要对, 故意泄漏时追溯要查得出来."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Iterable
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from PIL import Image

from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import ScrapePart
from amane.lineage import recorder, runtime
from amane.lineage.store import LineageStore
from amane.lineage.trace import TraceQuery, selfcheck, trace
from amane.net.http import PeekResult
from amane.parsing import ContentType
from tests.aggregate.moon_data import lunatics, with_extras, yonaka
from tests.aggregate.test_engine import MockCrawler
from tests.media.test_pipeline import FakeClient

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS, DB = "dmm", "javbus", "javdb"
NUMBER = "MOON-003"


class _Factory:
    def __init__(self, data: dict[str, MediaMetadata]) -> None:
        self._crawlers = {site: MockCrawler(meta) for site, meta in data.items()}

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._crawlers[name] for name in names if name in self._crawlers}


def _config() -> HotSettings:
    cfg = HotSettings()
    cfg.scraping.content_routes = {ContentType.CENSORED: [DMM, BUS, DB]}
    return cfg


def _extras(meta: MediaMetadata, site: str) -> MediaMetadata:
    return with_extras(meta, site).model_copy(update={"trailer_urls": [f"http://{site}/v.mp4"]})


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(s)
    yield s
    runtime.set_store(None)
    await s.close()


async def _scrape(
    repo: Repository, resource_store: ResourceStore, data: dict[str, MediaMetadata], *, minutes: float
) -> int:
    handler = ScrapeHandler(repo=repo, factory=_Factory(data), resource_store=resource_store, pipeline_config=_config())
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=minutes * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success and result.result is not None and result.result.metadata_id is not None
    return result.result.metadata_id


def _one_film(site_runtime: dict[str, int]) -> dict[str, MediaMetadata]:
    """同一部片三个站; ``site_runtime`` 里片长不同的是降级 / 排除的候选."""
    return {site: _extras(yonaka(runtime=minutes), site) for site, minutes in site_runtime.items()}


async def _rows(store: LineageStore, number: str = NUMBER) -> list[dict[str, Any]]:
    return await store.rows("field_values", {"number": number})


@pytest.mark.asyncio
async def test_every_value_has_the_right_source_and_verdict(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """dmm 选中了别的商品 (49 分, 降级): 图片 / 预告 / 评分 / 外部 ID / 剧照都不取它, 记录里每一项都有来源站, 没有 unsourced."""
    metadata_id = await _scrape(repo, resource_store, _one_film({DMM: 49, BUS: 147, DB: 147}), minutes=147)
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    rows = await _rows(store)
    by_field: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_field.setdefault(row["field"], []).append(row)

    for name in ("poster_urls", "thumb_urls", "trailer_urls"):
        assert by_field[name], name
        assert {r["origin"] for r in by_field[name]} == {"site"}
        assert {r["source_key"] for r in by_field[name]} <= {BUS, DB}  # 降级的 dmm 一张都不取
        assert all(f"//{DMM}/" not in str(r["value"]) for r in by_field[name])
        for r in by_field[name]:  # 来源与地址对得上
            assert f"//{r['source_key']}/" in r["value"]
    assert {r["source_key"] for r in by_field["scores"]} == {BUS, DB}
    assert {r["source_key"] for r in by_field["external_ids"]} == {BUS, DB}
    assert {r["source_key"] for r in by_field["extrafanart_urls"]} == {BUS, DB}
    assert {r["source_key"] for r in by_field["source_urls"]} == {BUS, DB}
    assert not [r for r in rows if r["origin"] == "unsourced"]
    verdicts = {v["site_key"]: v for v in await store.rows("identity_site_verdicts", {"number": NUMBER})}
    assert verdicts[DMM]["verdict"] == "demoted" and verdicts[BUS]["verdict"] == "accepted"
    assert (await selfcheck(store, [meta.model_dump()])) == [] or all(
        i.kind == "stale_pointer" for i in await selfcheck(store, [meta.model_dump()])
    )
    # 追溯: 没有任何被禁用 (排除 / 定不下) 的站给库值供值.
    assert (await trace(store, TraceQuery(verdicts=["excluded", "held"]))).rows == []


@pytest.mark.asyncio
async def test_excluded_other_film_never_leaks_and_a_deliberate_leak_is_traceable(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOON-003 型: dmm / r18dev 是总集编被排除. 正常刮削没有泄漏; 故意让引擎把被排除站的取值放进来 (模拟 bug), 追溯必须查得出来."""
    data = {
        DMM: _extras(lunatics(), DMM),
        "r18dev": _extras(lunatics(), "r18dev"),
        BUS: _extras(yonaka(), BUS),
        DB: _extras(yonaka(), DB),
    }
    cfg_routes = [DMM, "r18dev", BUS, DB]

    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)

    async def run() -> int:
        cfg = _config()
        cfg.scraping.content_routes = {ContentType.CENSORED: cfg_routes}
        handler = ScrapeHandler(repo=repo, factory=_Factory(data), resource_store=resource_store, pipeline_config=cfg)
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
        )
        assert result.success and result.result is not None
        return result.result.metadata_id or 0

    await run()
    clean = await trace(store, TraceQuery(verdicts=["excluded", "held"]))
    assert clean.rows == []  # 没有泄漏: 被排除的站没有任何库值
    assert {r["verdict"] for r in await store.rows("identity_site_verdicts", {"number": NUMBER})} >= {"excluded"}

    from amane.aggregate import engine

    monkeypatch.setattr(engine.ExecutionState, "usable", property(lambda self: dict(self.fetched)))
    assemble = engine._assemble_url_fields  # 图片另有一道挡 (被排除站的图不进候选), 一起放开

    def leaky(*args: Any, **kwargs: Any) -> None:
        assemble(*args, **{**kwargs, "barred": (), "demoted": ()})

    monkeypatch.setattr(engine, "_assemble_url_fields", leaky)
    await run()  # 再刮一次, 这回引擎把被排除站的值也算进去了
    leaked = await trace(store, TraceQuery(verdicts=["excluded", "held"]))
    assert leaked.rows, "故意泄漏必须能被追溯查出来"
    assert {(r.source_key or "").split(":")[0] for r in leaked.rows} <= {DMM, "r18dev"}
    assert {r.field for r in leaked.rows} & {"poster_urls", "thumb_urls", "trailer_urls"}
    # 发行日 (release_digital / release_physical 没有自己的 field_sources) 的泄漏也要记到来源站名下, 不是 unsourced.
    dates = [r for r in await _rows(store) if r["field"] in ("release_digital", "release_physical")]
    assert dates and all(
        r["origin"] == "site" and (r["source_key"] or "").split(":")[0] in {DMM, "r18dev"} for r in dates
    )
    # 程序按版次判定追加的「特典版」标签不是哪个站给的值 (故意泄漏时被排除站的特典版标题也进了取值, 按版次判定加了标签): 不算无来源.
    assert not [
        r
        for r in await _rows(store)
        if r["origin"] == "unsourced" and not (r["field"] == "tags" and "特典版" in str(r["value"]))
    ]
    assert leaked.suspect_sites[NUMBER] and set(leaked.suspect_sites[NUMBER]) <= {DMM, "r18dev"}


async def _scrape_with_images(
    repo: Repository, resource_store: ResourceStore, data: dict[str, MediaMetadata], routes: list[str], minutes: float
) -> int:
    """走真实物化与裁切: 网络客户端换成伪的, 按地址写出预设尺寸的图."""
    sizes = {u: (800, 538) for m in data.values() for u in [*m.thumb_urls, *m.poster_urls]}
    cfg = _config()
    cfg.scraping.content_routes = {ContentType.CENSORED: routes}
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=FakeClient(sizes),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=minutes * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success and result.result is not None
    return result.result.metadata_id or 0


def _cover_only(meta: MediaMetadata) -> MediaMetadata:
    """只有封面 (横版), 没有海报."""
    return meta.model_copy(update={"poster_urls": []})


@pytest.mark.asyncio
async def test_cropped_poster_points_back_to_the_site_whose_cover_it_was_cut_from(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """dmm 被降级 (别的商品) 且带着自己的海报; 别的站只有封面: 海报从别站的封面裁出, 不拿 dmm 的海报兜底;
    裁切出的本地地址在第二层记原网址和原站."""
    data = {
        DMM: _extras(yonaka(runtime=49), DMM),
        BUS: _cover_only(_extras(yonaka(runtime=147), BUS)),
        DB: _cover_only(_extras(yonaka(runtime=147), DB)),
    }
    metadata_id = await _scrape_with_images(repo, resource_store, data, [DMM, BUS, DB], 147)
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.poster_urls and meta.poster_urls[0].startswith("/api/resources/")
    poster = next(r for r in await _rows(store) if r["field"] == "poster_urls")
    assert (poster["origin"], poster["source_key"]) == ("site", BUS)
    assert poster["resource_url"] == f"http://{BUS}/t.jpg"
    assert not [r for r in await _rows(store) if r["origin"] == "unsourced"]


@pytest.mark.parametrize("why", ["crop_fails", "crop_poster_off"])
@pytest.mark.asyncio
async def test_demoted_poster_is_the_last_candidate_and_keeps_its_source_in_the_second_layer(
    repo: Repository,
    resource_store: ResourceStore,
    store: LineageStore,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    """别的站只有封面、裁切没成功 (或关了 crop_poster): 海报用降级站 dmm 的作最后候选, 第二层照常记来源站 (不是 unsourced)."""
    from amane.media import pipeline

    if why == "crop_fails":
        monkeypatch.setattr(pipeline, "crop_poster", lambda *args, **kwargs: False)
    data = {
        DMM: _extras(yonaka(runtime=49), DMM),
        BUS: _cover_only(_extras(yonaka(runtime=147), BUS)),
        DB: _cover_only(_extras(yonaka(runtime=147), DB)),
    }
    sizes = {u: (800, 538) for m in data.values() for u in [*m.thumb_urls, *m.poster_urls]}
    cfg = _config()
    cfg.scraping.content_routes = {ContentType.CENSORED: [DMM, BUS, DB]}
    cfg.scraping.crop_poster = why != "crop_poster_off"
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=FakeClient(sizes),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success and result.result is not None and result.result.metadata_id is not None
    meta = await repo.get_metadata(result.result.metadata_id)
    assert meta is not None and meta.poster_urls == [f"http://{DMM}/p.jpg"]
    assert not any(DMM in url for url in meta.thumb_urls)  # 封面仍不取降级站的
    poster = next(r for r in await _rows(store) if r["field"] == "poster_urls")
    assert (poster["origin"], poster["source_key"]) == ("site", DMM)
    assert not [r for r in await _rows(store) if r["origin"] == "unsourced"]


@pytest.mark.asyncio
async def test_leaked_cover_cut_into_a_poster_is_traceable_to_the_excluded_site(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """故意泄漏: 被排除的总集编站的封面被裁成海报写进库; 第二层把它记到那个站名下, 追溯 (按被排除) 查得出来, 并带原网址."""
    from amane.aggregate import engine

    data = {
        DMM: _cover_only(_extras(lunatics(), DMM)),
        "r18dev": _cover_only(_extras(lunatics(), "r18dev")),
        BUS: _extras(yonaka(), BUS).model_copy(update={"poster_urls": [], "thumb_urls": []}),
        DB: _extras(yonaka(), DB).model_copy(update={"poster_urls": [], "thumb_urls": []}),
    }
    monkeypatch.setattr(engine.ExecutionState, "usable", property(lambda self: dict(self.fetched)))
    await _scrape_with_images(repo, resource_store, data, [DMM, "r18dev", BUS, DB], 147)
    leaked = await trace(store, TraceQuery(verdicts=["excluded", "held"], fields=["poster_urls", "thumb_urls"]))
    assert leaked.rows
    posters = [r for r in leaked.rows if r.field == "poster_urls"]
    assert posters and posters[0].source_key and posters[0].source_key.split(":")[0] in {DMM, "r18dev"}
    rows = [r for r in await _rows(store) if r["field"] == "poster_urls"]
    assert rows[0]["resource_url"].startswith("http://") and rows[0]["resource_url"].endswith("/t.jpg")


async def _scrape_demoted_poster(
    repo: Repository,
    resource_store: ResourceStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    client: FakeClient | None,
    crop_fails: bool = False,
    materialize_raises: bool = False,
) -> tuple[Any, dict[str, dict[str, str]]]:
    """dmm 被降级且带海报, 别的站只有封面; 返回库里的影片和刮削时引擎给第二层的 item_sources."""
    from amane.handlers import scrape as scrape_mod
    from amane.media import pipeline

    if crop_fails:
        monkeypatch.setattr(pipeline, "crop_poster", lambda *args, **kwargs: False)
    if materialize_raises:

        async def boom(*_: Any, **__: Any) -> Any:
            raise RuntimeError("materialize failed")

        monkeypatch.setattr(scrape_mod, "materialize_images", boom)
    captured: dict[str, dict[str, str]] = {}
    original = scrape_mod.record_scrape

    async def spy(*args: Any, **kwargs: Any) -> Any:
        captured.update({k: dict(v) for k, v in kwargs["result"].metadata.item_sources.items()})
        return await original(*args, **kwargs)

    monkeypatch.setattr(scrape_mod, "record_scrape", spy)
    data = {
        DMM: _extras(yonaka(runtime=49), DMM),
        BUS: _cover_only(_extras(yonaka(runtime=147), BUS)),
        DB: _cover_only(_extras(yonaka(runtime=147), DB)),
    }
    cfg = _config()
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=client,  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success and result.result is not None and result.result.metadata_id is not None
    return await repo.get_metadata(result.result.metadata_id), captured


def _all_sizes() -> dict[str, tuple[int, int]]:
    return {f"http://{s}/{n}.jpg": (800, 538) for s in (DMM, BUS, DB) for n in ("t", "p")}


@pytest.mark.parametrize("how", ["no_client", "materialize_raises"])
@pytest.mark.asyncio
async def test_demoted_poster_used_when_materialization_did_not_happen(
    repo: Repository,
    resource_store: ResourceStore,
    store: LineageStore,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    client = FakeClient(_all_sizes()) if how == "materialize_raises" else None
    meta, _ = await _scrape_demoted_poster(
        repo, resource_store, monkeypatch, client=client, materialize_raises=how == "materialize_raises"
    )
    assert meta.poster_urls == [f"http://{DMM}/p.jpg"]
    poster = next(r for r in await _rows(store) if r["field"] == "poster_urls")
    assert (poster["origin"], poster["source_key"]) == ("site", DMM)
    assert "demoted_fallback" in (poster["steps"] or "")
    assert not [r for r in await _rows(store) if r["origin"] == "unsourced"]
    # 演员是作品字段, 降级站排在前面照常取, 不记兜底标记.
    actor_rows = [r for r in await _rows(store) if r["field"] == "actors"]
    assert actor_rows and all("demoted_fallback" not in (r["steps"] or "") for r in actor_rows)


@pytest.mark.asyncio
async def test_cropped_poster_has_no_trace_of_the_demoted_poster(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta, item_sources = await _scrape_demoted_poster(
        repo, resource_store, monkeypatch, client=FakeClient(_all_sizes())
    )
    assert meta.poster_urls and meta.poster_urls[0].startswith("/api/resources/")
    assert DMM not in item_sources["poster_urls"].values()
    posters = [r for r in await _rows(store) if r["field"] == "poster_urls"]
    assert posters and all(r["source_key"] != DMM and "demoted_fallback" not in (r["steps"] or "") for r in posters)


@pytest.mark.asyncio
async def test_demoted_poster_whose_download_failed_keeps_its_address_and_source(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(_all_sizes(), fail={f"http://{DMM}/p.jpg"})
    meta, item_sources = await _scrape_demoted_poster(repo, resource_store, monkeypatch, client=client, crop_fails=True)
    assert meta.poster_urls == [f"http://{DMM}/p.jpg"]
    assert item_sources["poster_urls"] == {f"http://{DMM}/p.jpg": DMM}
    poster = next(r for r in await _rows(store) if r["field"] == "poster_urls")
    assert (poster["origin"], poster["source_key"]) == ("site", DMM)
    assert not [r for r in await _rows(store) if r["origin"] == "unsourced"]


class _PeekingClient(FakeClient):
    """能只读文件头的伪客户端: 按预设尺寸现做一张 JPEG 回前 ``limit`` 字节."""

    async def peek_bytes(self, url: str, limit: int, **_kwargs: Any) -> PeekResult:
        buf = BytesIO()
        Image.new("RGB", self._sizes[url], "blue").save(buf, "JPEG")
        return PeekResult(buf.getvalue()[:limit], 206, url)


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_thumbs", [False, True], ids=["unlocked", "thumb_urls_locked"])
async def test_ratio_gate_notes_reach_field_values_steps(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, lock_thumbs: bool
) -> None:
    """javbus 排在 dmm 前面, 它的封面 (16:9) 与 dmm 的夹页比例不符: 库里封面首选换成 dmm, 第二层 steps 记着取舍 (用的、被换掉的).
    第一次只走 dmm (没有取舍, 无留痕); ``thumb_urls`` 被锁定时第二次刮不改它, 留痕也不并进来."""
    sizes = {f"http://{BUS}/t.jpg": (1920, 1080), f"http://{DMM}/t.jpg": (800, 538)}
    sizes |= {f"http://{s}/p.jpg": (380, 540) for s in (BUS, DMM)}
    cfg = _config()
    data = {site: _extras(yonaka(runtime=147), site) for site in (BUS, DMM)}
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=_PeekingClient(sizes),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    payload = ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    cfg.scraping.content_routes = {ContentType.CENSORED: [DMM]}
    first = await handler.handle(payload)
    assert first.success and first.result is not None and first.result.metadata_id is not None
    if lock_thumbs:
        await repo.set_metadata_locks(first.result.metadata_id, [MetadataField.THUMB_URLS])
    cfg.scraping.content_routes = {ContentType.CENSORED: [BUS, DMM]}
    result = await handler.handle(payload)
    assert result.success and result.result is not None and result.result.metadata_id is not None
    meta = await repo.get_metadata(result.result.metadata_id)
    assert meta is not None
    assert meta.thumb_urls[0] == f"http://{DMM}/t.jpg"
    rows = [r for r in await _rows(store) if r["field"] == "thumb_urls"]
    steps = "".join(str(r["steps"]) for r in rows)
    if lock_thumbs:
        assert "ratio_gate" not in steps
        return
    assert rows
    assert "ratio_gate:used:dmm:is_dmm:800x538:" in steps
    assert "ratio_gate:rejected:javbus:ratio_mismatch:1920x1080:vs:dmm:800x538:" in steps
    assert not [
        r for r in await _rows(store) if r["field"] == "poster_urls" and "ratio_gate:rejected" in str(r["steps"])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("poster_tol", "first_site"), [(0.05, BUS), (0.03, DMM)], ids=["within", "outside"])
async def test_poster_gate_uses_the_poster_tolerance_not_the_cover_one(
    repo: Repository, resource_store: ResourceStore, poster_tol: float, first_site: str
) -> None:
    """海报与 dmm 的比例差约 4%: 封面容差 (0.03) 不变, 海报容差 0.05 时留用 javbus 的, 0.03 时换回 dmm."""
    sizes = {f"http://{s}/t.jpg": (800, 538) for s in (BUS, DMM)}
    sizes |= {f"http://{BUS}/p.jpg": (600, 900), f"http://{DMM}/p.jpg": (500, 720)}
    cfg = _config()
    cfg.scraping.content_routes = {ContentType.CENSORED: [BUS, DMM]}
    cfg.scraping.cover_ratio_tolerance = 0.03
    cfg.scraping.poster_ratio_tolerance = poster_tol
    data = {site: _extras(yonaka(runtime=147), site) for site in (BUS, DMM)}
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=_PeekingClient(sizes),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success and result.result is not None and result.result.metadata_id is not None
    meta = await repo.get_metadata(result.result.metadata_id)
    assert meta is not None
    assert meta.poster_urls[0] == f"http://{first_site}/p.jpg"


_KEEP_PLOT = (
    "深夜番組「ヴェルフィーネクロニカ」に出演し、ヴェルフィーネクロニカのゲストと一緒に様々な奇抜な企画に挑戦した。"
)
"""原文里节目名括起来并反复出现 (保留判据要的正面证据)."""


class _KeepTranslator:
    """把简介里的「ヴェルフィーネクロニカ」原样留在译文里 (两次都保留)."""

    model_name = "test-model"

    async def translate(self, text: str, *_: object, **__: object) -> str:
        return "在深夜的综艺节目「ヴェルフィーネクロニカ」中出场，和嘉宾一起挑战了各种离奇的企划。"

    def overview_prompt_digest(self, *_: object, **__: object) -> str:
        return ""

    async def translate_overview(self, *_: object, **__: object) -> str | None:
        return None


@pytest.mark.asyncio
async def test_plot_kept_original_terms_are_recorded_in_steps(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """简介里保留原样的专有名词写进简介来源记录的留痕: 词与模型 (片、任务由记录自带)."""
    cfg = _config()
    cfg.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    cfg.llm.translate_fields = [MetadataField.PLOT]
    meta = _extras(yonaka(runtime=147), DMM).model_copy(update={"plot": _KEEP_PLOT})
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({DMM: meta}),
        resource_store=resource_store,
        pipeline_config=cfg,
        translator=_KeepTranslator(),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert result.success

    [row] = [r for r in await _rows(store) if r["field"] == "plot"]
    steps = json.loads(row["steps"] or "[]")
    assert "ヴェルフィーネクロニカ" in row["value"]
    assert "kept_original:ヴェルフィーネクロニカ" in steps and "kept_model:test-model" in steps
    assert row["number"] == NUMBER and "task_id" in row


class _PlainTranslator(_KeepTranslator):
    async def translate(self, text: str, *_: object, **__: object) -> str:
        return "在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划。"


@pytest.mark.asyncio
async def test_locked_plot_writes_no_kept_notes(
    repo: Repository, resource_store: ResourceStore, store: LineageStore
) -> None:
    """简介锁着、库里原值不换: 这次译文里的保留词不写任何留痕."""
    cfg = _config()
    cfg.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    cfg.llm.translate_fields = [MetadataField.PLOT]
    meta = _extras(yonaka(runtime=147), DMM).model_copy(update={"plot": _KEEP_PLOT})
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)

    async def run(translator: _KeepTranslator) -> int:
        handler = ScrapeHandler(
            repo=repo,
            factory=_Factory({DMM: meta}),
            resource_store=resource_store,
            pipeline_config=cfg,
            translator=translator,  # type: ignore[arg-type]
        )
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
        )
        assert result.success and result.result is not None and result.result.metadata_id is not None
        return result.result.metadata_id

    metadata_id = await run(_PlainTranslator())
    await repo.set_metadata_locks(metadata_id, [MetadataField.PLOT])
    await run(_KeepTranslator())

    plot_rows = await store.rows("field_values", {"number": NUMBER, "field": "plot"}, current=False)
    assert plot_rows
    assert all("kept_original" not in (r["steps"] or "") for r in plot_rows)
    assert all("ヴェルフィーネクロニカ" not in r["value"] for r in plot_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("part", [ScrapePart.metadata, ScrapePart.translation])
async def test_partial_rescrape_keeps_out_of_scope_value_rows(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, part: ScrapePart
) -> None:
    """(fork) 按部分重刮: 范围外字段 (海报) 的取值行沿用上一条判定. 各站只有封面, 海报是从封面裁出的本地地址:
    重新合并 / 重译后, 海报行的来源站、快照哈希与原始网址都不变 (按这次聚合重新认定就会丢掉原始网址)."""
    data = {
        BUS: _cover_only(_extras(yonaka(runtime=147), BUS)),
        DB: _cover_only(_extras(yonaka(runtime=147), DB)),
    }
    sizes = {u: (800, 538) for m in data.values() for u in [*m.thumb_urls, *m.poster_urls]}
    cfg = _config()
    cfg.scraping.content_routes = {ContentType.CENSORED: [BUS, DB]}
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(data),
        resource_store=resource_store,
        pipeline_config=cfg,
        web_client=FakeClient(sizes),  # type: ignore[arg-type]
    )
    media = await repo.create_media_file(library_id=1, path=f"/media/{NUMBER}.mp4", duration=147 * 60)
    first = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED)
    )
    assert first.success and first.result is not None and first.result.metadata_id is not None
    meta = await repo.get_metadata(first.result.metadata_id)
    assert meta is not None and meta.poster_urls and meta.poster_urls[0].startswith("/api/resources/")

    def poster_rows(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return [
            (r["value"], r["origin"], r["source_key"], r["payload_sha256"], r["resource_url"])
            for r in rows
            if r["field"] == "poster_urls"
        ]

    before = poster_rows(await _rows(store))
    assert before and before[0][2] == BUS and before[0][4] == f"http://{BUS}/t.jpg"

    again = await handler.handle(
        ScrapePayload(media_file_id=media.id, number=NUMBER, content_type=ContentType.CENSORED, parts={part})
    )
    assert again.success, again.error
    assert poster_rows(await _rows(store)) == before


@pytest.mark.asyncio
async def test_actor_rows_list_every_supporting_site_without_changing_the_hash(
    repo: Repository, resource_store: ResourceStore, store: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q336) 演员行的 ``derived_from`` 写全部支持站 (``AggregateResult.cast_evidence``), ``value_hash`` 不变."""
    metadata_id = await _scrape(repo, resource_store, _one_film({DMM: 147, BUS: 147, DB: 147}), minutes=147)
    before = {r["value"]: r["value_hash"] for r in await _rows(store) if r["field"] == "actors"}
    assert before
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    monkeypatch.setattr(recorder, "_cast_supporters", lambda _result: dict.fromkeys(meta.actors, (DMM, BUS, DB)))
    data = _one_film({DMM: 147, BUS: 147, DB: 147})
    handler = ScrapeHandler(repo=repo, factory=_Factory(data), resource_store=resource_store, pipeline_config=_config())
    assert (await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))).success
    rows = [r for r in await _rows(store) if r["field"] == "actors"]
    assert {r["value"]: r["value_hash"] for r in rows} == before
    for row in rows:
        assert json.loads(row["derived_from"]) == [DMM, BUS, DB]
