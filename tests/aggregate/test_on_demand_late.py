"""(fork) 按需站放到第二轮 (``SiteConfig.on_demand_late``): 别的来源已补上触发原因要补的字段就不请求; 身份存疑 / 旧快照复查照常请求;
第二轮在 ``_adopt_rescue`` 之前、有自己的取回时限."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from amane.aggregate import aggregate, engine, frozen_snapshots
from amane.aggregate.on_demand_gate import FILLED_BY_EARLIER, provisional_rescue_fill
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import MetadataField
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_identity import midv023
from tests.aggregate.test_on_demand import (
    BUS,
    DB,
    DMM,
    FIELDS,
    NUMBER,
    _complete,
    _db_film,
    _film,
    _marked_raw,
    _priority,
)

LIB = "javlibrary"
WB, WBO = "wayback_dmm", "wayback_official"
F = MetadataField
LIB_FIELDS = frozenset({F.TITLE, F.ACTORS, F.TAGS, F.RELEASE, F.RUNTIME, F.THUMB_URLS})
ACTRESS = "試験花子"


class Ordered(MockCrawler):
    """记下被请求的先后顺序."""

    def __init__(self, name: str, order: list[str], result: MediaMetadata | None) -> None:
        super().__init__(result)
        self._name, self._order = name, order

    async def fetch(self, query, options=None):
        self._order.append(self._name)
        return await super().fetch(query, options)


def _no_actor_main() -> MediaMetadata:
    return _complete(actors=[])


async def _run(
    crawlers: dict,
    *,
    rescue: set[str],
    rescue_fields: dict[str, frozenset[MetadataField]],
    late: set[str] | None = None,
    route: list[str] | None = None,
    on_demand: set[str] | None = None,
) -> Any:
    on_demand = {s for s in (DB, LIB) if s in crawlers} if on_demand is None else on_demand
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority(route or [DMM, BUS, *(s for s in (LIB, DB) if s in crawlers)]),
        rescue_sites=frozenset(rescue),
        rescue_fields=rescue_fields,
        on_demand_sites=frozenset(on_demand),
        on_demand_late_sites=frozenset({DB} if late is None else late),
        costar_supplement=False,
    )


def _report(result: Any, site: str) -> dict[str, Any]:
    return next(item for item in result.rescue_report if item["site"] == site)


def _crawlers(**extra: Any) -> dict:
    return {DMM: MockCrawler(_no_actor_main()), BUS: MockCrawler(_no_actor_main()), **extra}


@pytest.mark.asyncio
async def test_actors_filled_by_javlibrary_skip_javdb_in_second_round() -> None:
    lib, db = MockCrawler(_film(actors=[ACTRESS])), MockCrawler(_db_film())
    result = await _run(
        _crawlers(**{LIB: lib, DB: db}),
        rescue={LIB, DB},
        rescue_fields={LIB: LIB_FIELDS, DB: FIELDS[DB]},
    )
    assert lib.fetch_calls == [NUMBER] and db.fetch_calls == []
    assert _report(result, DB)["status"] == "skipped" and _report(result, DB)["reason"] == FILLED_BY_EARLIER
    assert [a.name for a in result.metadata.actors] == [ACTRESS]
    assert DB in result.frozen_sites and DB not in result.rescue_sources


@pytest.mark.asyncio
async def test_javdb_requested_in_second_round_after_javlibrary_gets_nothing() -> None:
    order: list[str] = []
    lib, db = Ordered(LIB, order, None), Ordered(DB, order, _db_film(actors=[ACTRESS]))
    result = await _run(
        _crawlers(**{LIB: lib, DB: db}),
        rescue={LIB, DB},
        rescue_fields={LIB: LIB_FIELDS, DB: FIELDS[DB]},
    )
    assert order == [LIB, DB]  # 先第一轮再第二轮
    assert "no_actors" in _report(result, DB)["triggers"]
    assert [a.name for a in result.metadata.actors] == [ACTRESS] and result.metadata.field_sources["actors"] == DB


@pytest.mark.asyncio
async def test_site_not_marked_late_is_requested_in_the_same_round() -> None:
    """没开 on_demand_late: 两个按需站同一轮并发请求, javdb 照常请求 (上游行为)."""
    lib, db = MockCrawler(_film(actors=[ACTRESS])), MockCrawler(_db_film(actors=[ACTRESS]))
    await _run(
        _crawlers(**{LIB: lib, DB: db}),
        rescue={LIB, DB},
        rescue_fields={LIB: LIB_FIELDS, DB: FIELDS[DB]},
        late=set(),
    )
    assert db.fetch_calls == [NUMBER]


def _archive_fields() -> dict[str, frozenset[MetadataField]]:
    return {WB: frozenset({F.ACTORS}), WBO: frozenset({F.ACTORS}), DB: FIELDS[DB]}


@pytest.mark.asyncio
async def test_two_agreeing_rescue_sources_skip_javdb_but_one_does_not() -> None:
    # U2b 保守口径: 兜底站至少两个一致才算已补
    two = _crawlers(**{WB: MockCrawler(_film(actors=[ACTRESS])), WBO: MockCrawler(_film(actors=[ACTRESS]))})
    db = MockCrawler(_db_film())
    result = await _run({**two, DB: db}, rescue={WB, WBO, DB}, rescue_fields=_archive_fields())
    assert db.fetch_calls == [] and _report(result, DB)["reason"] == FILLED_BY_EARLIER
    assert [a.name for a in result.metadata.actors] == [ACTRESS]

    one = _crawlers(**{WB: MockCrawler(_film(actors=[ACTRESS]))})
    db = MockCrawler(_db_film())
    result = await _run({**one, DB: db}, rescue={WB, DB}, rescue_fields=_archive_fields())
    assert db.fetch_calls == [NUMBER]  # 只有一个来源给名单: 照常请求, 本站佐证还有价值


def test_provisional_rescue_fill_rules() -> None:
    class Cand:
        def __init__(self, key: str, data: MediaMetadata, wanted: set[MetadataField]) -> None:
            self.key, self.data, self.wanted = key, data, frozenset(wanted)

    a = Cand("a", _film(actors=[ACTRESS], plot="p"), {F.ACTORS, F.PLOT})
    b = Cand("b", _film(actors=[ACTRESS]), {F.ACTORS})
    c = Cand("c", _film(actors=["別人"]), {F.ACTORS})
    male = Cand("m", _film(actors=[FilmActor(name="男優甲", gender="male")]), {F.ACTORS})  # type: ignore[arg-type]
    assert provisional_rescue_fill([a]) == {F.PLOT}  # 单一来源的演员不算已补
    assert provisional_rescue_fill([a, b]) == {F.PLOT, F.ACTORS}
    assert F.ACTORS not in provisional_rescue_fill([a, c])  # 没有共同名字: 互相矛盾
    assert provisional_rescue_fill([male]) == frozenset()
    # 没想要的字段不算
    assert provisional_rescue_fill([Cand("d", _film(plot="p"), {F.ACTORS})]) == frozenset()


@pytest.mark.asyncio
async def test_identity_unsettled_still_requests_the_late_site() -> None:
    data = midv023()
    full = {
        site: meta.model_copy(
            update={
                "plot": "p",
                "poster_urls": [f"http://{site}/p"],
                "thumb_urls": [f"http://{site}/t"],
                "extrafanart": [f"http://{site}/e"],
            }
        )
        for site, meta in data.items()
    }
    db = MockCrawler(full[DMM].model_copy(update={"score": 7.0, "score_max": 10.0}))
    crawlers = {"javdb2": MockCrawler(full[BUS]), BUS: MockCrawler(full[BUS]), DMM: MockCrawler(full[DMM]), DB: db}
    result = await aggregate(
        SearchQuery("MIDV-023"),
        crawlers,
        _priority(["javdb2", BUS, DMM]),
        rescue_sites=frozenset({DB}),
        rescue_fields=FIELDS,
        on_demand_sites=frozenset({DB}),
        on_demand_late_sites=frozenset({DB}),
        costar_supplement=False,
    )
    assert db.fetch_calls == ["MIDV-023"]
    assert "identity_unsettled" in _report(result, DB)["triggers"]


@pytest.mark.asyncio
async def test_stale_snapshot_recheck_still_requests_the_late_site() -> None:
    db = MockCrawler(_db_film())
    with frozen_snapshots(_marked_raw("held")):
        result = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(_complete()), BUS: MockCrawler(_complete()), DB: db},
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            on_demand_late_sites=frozenset({DB}),
            costar_supplement=False,
        )
    assert db.fetch_calls == [NUMBER] and _report(result, DB)["triggers"] == ["stale_snapshot"]


@pytest.mark.asyncio
async def test_second_round_has_its_own_timeout_and_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.3)
    cancelled: list[bool] = []

    class Hang:
        async def fetch(self, query, options=None):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    lib = MockCrawler(None)
    result = await _run(
        _crawlers(**{LIB: lib, DB: Hang()}),
        rescue={LIB, DB},
        rescue_fields={LIB: LIB_FIELDS, DB: FIELDS[DB]},
    )
    assert cancelled == [True]  # 第二轮的取回子任务被取消回收
    rep = _report(result, DB)
    assert rep["status"] == "timeout" and rep["reason"] == "fetch_timeout"
    assert result.metadata.title  # 前两段不受影响


@pytest.mark.asyncio
async def test_second_round_runs_before_rescue_adoption() -> None:
    """第二轮在 ``_adopt_rescue`` 之前: javdb 的演员与兜底站的名单一并核对 (单一兜底来源 + javdb 给的名单都在 rescue_candidates 里)."""
    wb, db = MockCrawler(_film(actors=[ACTRESS], plot="存档简介")), MockCrawler(_db_film(actors=[ACTRESS]))
    fields = {WB: frozenset({F.ACTORS, F.PLOT}), DB: FIELDS[DB]}
    result = await _run({**_crawlers(), WB: wb, DB: db}, rescue={WB, DB}, rescue_fields=fields)
    assert db.fetch_calls == [NUMBER]
    assert [a.name for a in result.metadata.actors] == [ACTRESS]
    assert result.metadata.field_sources["actors"] == DB  # 按需站先重组进结果, 兜底采用阶段名单已不空
