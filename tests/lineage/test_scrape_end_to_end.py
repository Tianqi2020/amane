"""端到端: 真实 aggregate + ScrapeHandler + 第二层存储; 每张图、预告、评分、外部 ID、剧照的来源与来源站判定都要对, 故意泄漏时追溯要查得出来."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.lineage import runtime
from amane.lineage.store import LineageStore
from amane.lineage.trace import TraceQuery, selfcheck, trace
from amane.parsing import ContentType
from tests.aggregate.moon_data import lunatics, with_extras, yonaka
from tests.aggregate.test_engine import MockCrawler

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
    await run()  # 再刮一次, 这回引擎把被排除站的值也算进去了
    leaked = await trace(store, TraceQuery(verdicts=["excluded", "held"]))
    assert leaked.rows, "故意泄漏必须能被追溯查出来"
    assert {(r.source_key or "").split(":")[0] for r in leaked.rows} <= {DMM, "r18dev"}
    assert {r.field for r in leaked.rows} & {"poster_urls", "thumb_urls", "trailer_urls"}
    assert leaked.suspect_sites[NUMBER] and set(leaked.suspect_sites[NUMBER]) <= {DMM, "r18dev"}
