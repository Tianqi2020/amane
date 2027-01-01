"""(fork) 按需站请求闸门 (``aggregate/on_demand_gate``): 触发原因对应的字段补不了就不请求."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.on_demand_gate import TRIGGER_UNFILLABLE, fillable_trigger_fields
from amane.aggregate.rescue import RescueTrigger
from amane.crawlers.models import SearchQuery
from amane.enums import MetadataField as F
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_on_demand import BUS, DB, DMM, NUMBER, _complete, _db_film, _film

HMV = "hmv"
DB_FIELDS = frozenset({F.TITLE, F.ACTORS, F.DIRECTORS, F.TAGS, F.SERIES, F.RELEASE, F.RUNTIME, F.THUMB_URLS})
HMV_FIELDS = frozenset({F.PLOT, F.DIRECTORS})


def test_fillable_pure_function() -> None:
    allowed = {F.ACTORS, F.DIRECTORS, F.RELEASE}
    empty = {F.ACTORS, F.DIRECTORS, F.PLOT, F.RELEASE}
    # 缺简介: 站点补不了简介, 只空着导演也不算
    assert fillable_trigger_fields([RescueTrigger.NO_PLOT], allowed, empty) == frozenset()
    assert fillable_trigger_fields([RescueTrigger.NO_ACTORS], allowed, empty) == {F.ACTORS}
    assert fillable_trigger_fields([RescueTrigger.NO_ACTORS], allowed, {F.PLOT}) == frozenset()  # 已有值
    assert fillable_trigger_fields([RescueTrigger.PRIMARY_MISSING], allowed, empty) == {F.RELEASE}
    assert fillable_trigger_fields([RescueTrigger.PRIMARY_MISSING, RescueTrigger.NO_PLOT], allowed, empty) == {
        F.RELEASE
    }
    # 身份存疑 / 共演缺口不对应字段
    assert (
        fillable_trigger_fields([RescueTrigger.IDENTITY_UNSETTLED, RescueTrigger.COSTAR_GAP], allowed, empty)
        == frozenset()
    )
    assert fillable_trigger_fields([], allowed, empty) == frozenset()


def _prio(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


async def _run(crawlers: dict, rescue_fields: dict, on_demand: set[str], rescue: set[str]) -> Any:
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _prio([DMM, BUS]),
        rescue_sites=frozenset(rescue),
        rescue_fields=rescue_fields,
        on_demand_sites=frozenset(on_demand),
        costar_supplement=False,
    )


def _report(result: Any, site: str) -> dict[str, Any]:
    return next(item for item in result.rescue_report if item["site"] == site)


@pytest.mark.asyncio
async def test_missing_plot_with_only_directors_empty_skips_javdb_but_not_hmv() -> None:
    main = _complete(plot=None, tags=["ドラマ"])
    db, hmv = MockCrawler(_db_film()), MockCrawler(_film(plot="HMV 簡介", directors=["監督"]))
    result = await _run(
        {DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db, HMV: hmv},
        {DB: DB_FIELDS, HMV: HMV_FIELDS},
        {DB, HMV},
        {DB, HMV},
    )
    assert db.fetch_calls == []
    assert _report(result, DB)["status"] == "skipped" and _report(result, DB)["reason"] == TRIGGER_UNFILLABLE
    assert hmv.fetch_calls == [NUMBER]
    assert result.metadata.plot == "HMV 簡介"
    assert DB in result.frozen_sites


@pytest.mark.asyncio
async def test_primary_missing_with_empty_release_requests_javdb() -> None:
    main = _film(
        thumb_urls=["http://bus/t.jpg"],
        release=None,
        plot="p",
        extrafanart=["http://b/e.jpg"],
        poster_urls=["http://b/p.jpg"],
    )
    db = MockCrawler(_db_film(release="2018-08-19"))
    result = await _run({DMM: MockCrawler(None), BUS: MockCrawler(main), DB: db}, {DB: DB_FIELDS}, {DB}, {DB})
    assert db.fetch_calls == [NUMBER]
    assert "primary_missing" in _report(result, DB)["triggers"]


def test_primary_missing_also_wants_series_publisher_tags_but_not_directors() -> None:
    allowed = {F.SERIES, F.PUBLISHER, F.TAGS, F.DIRECTORS}
    got = fillable_trigger_fields([RescueTrigger.PRIMARY_MISSING], allowed, allowed)
    assert got == {F.SERIES, F.PUBLISHER, F.TAGS}


@pytest.mark.asyncio
async def test_trigger_unfillable_keeps_the_old_snapshot_and_stills_when_another_site_reassembles() -> None:
    """跳过 javdb 只记报告, 不动 state.fetched: 旧快照仍在 raw 里, 同轮 hmv 重组时 javdb 给过的剧照 / 标签不丢."""
    from amane.aggregate import frozen_snapshots

    old = _db_film(tags=["旧タグ"], extrafanart=["http://db/old-e.jpg"]).model_dump()
    main = _complete(plot=None, tags=[], extrafanart=[])
    hmv = MockCrawler(_film(plot="HMV 簡介"))
    db = MockCrawler(_db_film())
    with frozen_snapshots({DB: old}):
        result = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db, HMV: hmv},
            defaultdict(lambda: [DMM, BUS, HMV, DB]),
            cache={DB: old},
            rescue_sites=frozenset({DB, HMV}),
            rescue_fields={DB: frozenset({F.TITLE, F.DIRECTORS}), HMV: HMV_FIELDS},
            on_demand_sites=frozenset({DB, HMV}),
            costar_supplement=False,
        )
    assert db.fetch_calls == [] and _report(result, DB)["reason"] == TRIGGER_UNFILLABLE
    assert hmv.fetch_calls == [NUMBER]
    assert DB in result.raw  # 旧快照没被踢出
    assert result.metadata.field_sources.get("tags") == DB
    assert any("old-e.jpg" in u for urls in result.metadata.extrafanart_urls.values() for u in urls)


@pytest.mark.asyncio
async def test_nothing_to_fill_keeps_the_old_snapshot_and_stills_when_another_site_reassembles() -> None:
    """Q219: javdb 能补的字段都已有值 (nothing_to_fill) 时同样只记报告, 不置 state.fetched = None:
    同轮 hmv 重组后旧快照仍在 raw 里, 剧照不丢, field_sources 与 raw 一致."""
    from amane.aggregate import frozen_snapshots

    old = _db_film(tags=["旧タグ"], extrafanart=["http://db/old-e.jpg"]).model_dump()
    main = _complete(plot=None, tags=[], extrafanart=[], directors=["監督"])
    hmv = MockCrawler(_film(plot="HMV 簡介"))
    db = MockCrawler(_db_film())
    with frozen_snapshots({DB: old}):
        result = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db, HMV: hmv},
            defaultdict(lambda: [DMM, BUS, HMV, DB]),
            cache={DB: old},
            rescue_sites=frozenset({DB, HMV}),
            rescue_fields={DB: frozenset({F.TITLE, F.DIRECTORS}), HMV: HMV_FIELDS},
            on_demand_sites=frozenset({DB, HMV}),
            costar_supplement=False,
        )
    assert db.fetch_calls == [] and _report(result, DB)["reason"] == "nothing_to_fill"
    assert hmv.fetch_calls == [NUMBER]
    assert DB in result.raw and DB in result.frozen_sites  # 旧快照没被踢出, 冻结
    sources = set(result.metadata.field_sources.values())
    assert DB in sources and all(
        site in result.raw for site in sources if site in (DB, HMV)
    )  # field_sources 指向的站 raw 里都有
    assert any("old-e.jpg" in u for urls in result.metadata.extrafanart_urls.values() for u in urls)


@pytest.mark.asyncio
async def test_queue_extension_of_the_deadline_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """排队不计入取回时限, 但顺延有上限 (RESCUE_QUEUE_MAX): 一直排队的站到顶后被取消, 报告 queue_timeout."""
    import asyncio

    from amane.aggregate import engine
    from amane.crawlers.queue_clock import current_queue_clock

    monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.2)
    monkeypatch.setattr(engine, "RESCUE_QUEUE_MAX", 0.3)

    class Stuck:
        async def fetch(self, query, options=None):
            clock = current_queue_clock()
            assert clock is not None
            clock.begin()
            await asyncio.sleep(30)

    main = _complete(actors=[])
    async with asyncio.timeout(10):
        result = await _run(
            {DMM: MockCrawler(main), BUS: MockCrawler(main), DB: Stuck()},
            {DB: DB_FIELDS},
            {DB},
            {DB},
        )
    assert _report(result, DB)["status"] == "timeout" and _report(result, DB)["reason"] == "queue_timeout"


@pytest.mark.asyncio
async def test_rescue_limits_follow_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q576) 取回限时与排队顺延上限按设置."""
    import asyncio

    from amane.config.manager import HotSettings
    from amane.crawlers.queue_clock import current_queue_clock

    hot = HotSettings()
    object.__setattr__(hot.scraping, "rescue_timeout_seconds", 0.2)
    object.__setattr__(hot.scraping, "rescue_queue_max_seconds", 0.3)
    monkeypatch.setattr("amane.live_setting._source", lambda: hot)

    class Stuck:
        async def fetch(self, query, options=None):
            clock = current_queue_clock()
            assert clock is not None
            clock.begin()
            await asyncio.sleep(30)

    main = _complete(actors=[])
    async with asyncio.timeout(10):
        result = await _run(
            {DMM: MockCrawler(main), BUS: MockCrawler(main), DB: Stuck()},
            {DB: DB_FIELDS},
            {DB},
            {DB},
        )
    assert _report(result, DB)["status"] == "timeout" and _report(result, DB)["reason"] == "queue_timeout"
