"""第二层记录与追溯查询: 通用构造的数据 (不针对具体番号 / 片商)."""

from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.models import AggregatedMetadata, AggregateResult
from amane.lineage.product import product_key_of_url
from amane.lineage.recorder import build_values, record_scrape
from amane.lineage.store import LineageStore, payload_sha256
from amane.lineage.trace import TraceQuery, selfcheck, trace


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    yield s
    await s.close()


def _snap(title: str, runtime: int, *, poster: str, actors: tuple[str, ...] = ("甲",), **extra: Any) -> dict[str, Any]:
    return {
        "number": "ABC-001",
        "title": title,
        "runtime": runtime,
        "actors": [{"name": a} for a in actors],
        "poster_urls": [poster],
        "thumb_urls": [],
        "trailer_urls": [],
        "tags": ["t1"],
        **extra,
    }


def _meta(raw: dict[str, Any], **values: Any) -> Any:
    base: dict[str, Any] = {
        "id": 1,
        "number": "ABC-001",
        "variant": "",
        "locked_fields": [],
        "title": "good",
        "runtime": 120,
        "actors": ["甲"],
        "poster_urls": ["https://img.example/good.jpg"],
        "tags": ["t1"],
        "raw": raw,
    }
    return SimpleNamespace(
        **{**base, **values},
        **dict.fromkeys(("plot", "studio", "publisher", "series", "release", "release_physical", "release_digital")),
        directors=[],
        thumb_urls=[],
        trailer_urls=[],
        extrafanart_urls={},
        scores={},
        external_ids={},
        source_urls={},
        rating=None,
    )


def _result(**kw: Any) -> AggregateResult:
    return AggregateResult(
        metadata=AggregatedMetadata(number="ABC-001"),
        field_sources=kw.pop(
            "field_sources",
            {"title": "siteA", "runtime": "siteA", "actors": "siteA", "poster_urls": "siteA", "tags": "siteA"},
        ),
        failed_sites=[],
        sites_queried=["siteA", "siteB"],
        raw={},
        log="",
        **kw,
    )


def _raw() -> dict[str, Any]:
    good = _snap("good", 120, poster="https://img.example/good.jpg")
    bad = _snap("bad", 49, poster="https://img.example/bad.jpg", actors=("乙",))
    bad["_identity"] = {"state": "excluded", "at": "t", "basis": "file_duration"}
    return {"siteA": good, "siteB": bad}


@pytest.mark.asyncio
async def test_values_are_recorded_per_item_with_their_sources(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    rows = build_values(meta, _result().field_sources, raw, task_id=7)
    poster = next(r for r in rows if r["field"] == "poster_urls")
    assert poster["source_key"] == "siteA" and poster["origin"] == "site"
    assert poster["payload_sha256"] == payload_sha256(raw["siteA"]) and poster["task_id"] == 7
    assert {r["field"] for r in rows} >= {"title", "runtime", "actors", "poster_urls", "tags"}


@pytest.mark.asyncio
async def test_excluded_site_never_supplies_an_item(store: LineageStore) -> None:
    """图片只在被排除的站里有: 找不到未被排除的来源, 标 processed 并退回字段来源站, 不会把被排除的站记成来源."""
    raw = _raw()
    meta = _meta(raw, poster_urls=["https://img.example/bad.jpg"])
    rows = build_values(meta, _result().field_sources, raw, task_id=None)
    poster = next(r for r in rows if r["field"] == "poster_urls")
    assert poster["source_key"] == "siteA" and poster["steps"] is not None and "processed" in poster["steps"]


@pytest.mark.asyncio
async def test_record_and_trace_by_verdict_and_history(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    result = _result(excluded_sources=[{"site": "siteB", "basis": "file_duration", "dimensions": ["runtime"]}])
    judgment_id = await record_scrape(
        store, meta=meta, result=result, snapshots=raw, task_id=3, media_file_id=None, file_duration=7200.0
    )
    assert judgment_id > 0
    everything = await trace(store, TraceQuery())
    assert everything.rows and everything.by_number == {"ABC-001": len(everything.rows)}
    # 被排除的站没有任何库值来源.
    barred = await trace(store, TraceQuery(verdicts=["excluded"]))
    assert barred.rows == []
    accepted = await trace(store, TraceQuery(sites=["siteA"], fields=["title"]))
    assert [r.value for r in accepted.rows] == ["good"] and accepted.suspect_sites == {"ABC-001": ["siteA"]}

    # 第二次刮削把 siteA 判成另一部: 当前行来源被排除, 历史行 (曾经受影响) 能查到当时写了什么、之后被判成什么.
    raw2 = {**raw, "siteA": {**raw["siteA"], "_identity": {"state": "excluded", "at": "t2"}}}
    raw2["siteB"] = _snap("good", 120, poster="https://img.example/good.jpg")
    meta2 = _meta(raw2)
    await record_scrape(
        store,
        meta=meta2,
        result=_result(
            field_sources={**_result().field_sources, "title": "siteB"},
            excluded_sources=[{"site": "siteA", "basis": "x"}],
        ),
        snapshots=raw2,
        task_id=4,
        media_file_id=None,
        file_duration=7200.0,
    )
    current = await trace(store, TraceQuery(fields=["title"]))
    assert [r.source_key for r in current.rows] == ["siteB"]
    affected = await trace(store, TraceQuery(ever_affected=True))
    old = [r for r in affected.rows if r.source_key == "siteA" and r.field == "title"]
    assert [r.superseded_at is not None for r in old] == [True]  # 以前写进库的值, 后来被判为另一部
    assert "excluded" in old[0].later_verdicts


@pytest.mark.asyncio
async def test_selfcheck_lists_values_without_a_record(store: LineageStore) -> None:
    raw = _raw()
    meta = _meta(raw)
    await record_scrape(
        store, meta=meta, result=_result(), snapshots=raw, task_id=None, media_file_id=None, file_duration=None
    )
    current = {
        k: getattr(meta, k)
        for k in (
            "number",
            "variant",
            "title",
            "runtime",
            "actors",
            "poster_urls",
            "tags",
            "directors",
            "thumb_urls",
            "trailer_urls",
            "extrafanart_urls",
            "scores",
            "external_ids",
            "source_urls",
            "plot",
            "studio",
            "publisher",
            "series",
            "release",
            "release_physical",
            "release_digital",
        )
    }
    ok = await selfcheck(store, [{**current, "lineage_judgment_id": 1}])
    assert [i for i in ok if i.kind != "stale_pointer"] == []
    # 库里多出一个没有记录的值, 另有一部从没记录过的片.
    drift = await selfcheck(
        store,
        [
            {**current, "lineage_judgment_id": 1, "plot": "新增的简介"},
            {**current, "number": "ZZZ-9", "lineage_judgment_id": None},
        ],
    )
    kinds = {(i.number, i.kind, i.field) for i in drift}
    assert ("ABC-001", "no_source_record", "plot") in kinds
    assert ("ZZZ-9", "no_judgment", None) in kinds


def test_product_key_rule_is_generic() -> None:
    assert product_key_of_url("https://video.dmm.co.jp/av/content/?id=abcd00010") == "0:abcd:10:"
    assert product_key_of_url("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1abcd010/") == "1:abcd:10:"
    assert product_key_of_url("https://pics.dmm.co.jp/digital/video/1abcd00010c/1abcd00010cpl.jpg") == "1:abcd:10:c"
    assert product_key_of_url("https://other.example/?id=abcd00010") is None
    assert product_key_of_url("https://video.dmm.co.jp/av/content/?id=abcd00010") != product_key_of_url(
        "https://pics.dmm.co.jp/digital/video/1abcd00010c/x.jpg"
    )
