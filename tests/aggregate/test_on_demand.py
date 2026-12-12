"""按需站 (``SiteConfig.on_demand``, 如 javdb) 在聚合第三段: 只有权威来源没有结果 / 关键字段有空 / 身份核对存疑时才请求;
没触发时旧快照冻结原样保留, 评分照常并入, 报告里写明请求或不请求的原因."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.engine import ON_DEMAND_NOT_TRIGGERED
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField
from amane.net.errors import FailureReason, SourceError
from amane.net.site_session import ACCOUNT_SUSPENDED_DETAIL, BUDGET_EXHAUSTED_DETAIL
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_identity import midv023

DMM, BUS, LIB, DB = "dmm", "javbus", "javlibrary", "javdb"
NUMBER = "TST-123"
FIELDS = {
    DB: frozenset(
        {
            MetadataField.TITLE,
            MetadataField.ACTORS,
            MetadataField.TAGS,
            MetadataField.RELEASE,
            MetadataField.RUNTIME,
            MetadataField.THUMB_URLS,
            MetadataField.EXTRAFANART,
        }
    )
}


def _film(**kw: Any) -> MediaMetadata:
    base: dict[str, Any] = {
        "number": NUMBER,
        "title": "朝の散歩と夏の約束",
        "release": "2018-08-19",
        "runtime": 148,
        "actors": ["試験花子"],
    }
    base.update(kw)
    return MediaMetadata.model_validate(base)


def _complete(**kw: Any) -> MediaMetadata:
    """简介 / 竖版封面 / 缩略图 / 剧照 / 演员都不缺的权威来源结果."""
    base: dict[str, Any] = {
        "plot": "あらすじ",
        "poster_urls": ["http://dmm/p.jpg"],
        "thumb_urls": ["http://dmm/t.jpg"],
        "extrafanart": ["http://dmm/e.jpg"],
        "score": 8.0,
        "score_max": 10.0,
    }
    return _film(**{**base, **kw})


def _db_film(**kw: Any) -> MediaMetadata:
    base: dict[str, Any] = {
        "thumb_urls": ["http://db/t.jpg"],
        "extrafanart": ["http://db/e1.jpg"],
        "tags": ["ドラマ"],
        "score": 4.5,
        "score_max": 5.0,
        "score_count": 120,
        "source_url": "https://javdb.example.test/v/xyz",
    }
    return _film(**{**base, **kw})


def _priority(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


async def _run(crawlers: dict, *, cache: dict | None = None, route: list[str] | None = None) -> Any:
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority(route or [DMM, BUS]),
        cache=cache,
        rescue_sites=frozenset({DB}),
        rescue_fields=FIELDS,
        on_demand_sites=frozenset({DB}),
        costar_supplement=False,
    )


def _report(result: Any, site: str = DB) -> dict[str, Any]:
    return next(item for item in result.rescue_report if item["site"] == site)


@pytest.mark.asyncio
async def test_complete_film_does_not_request_and_freezes_the_old_snapshot() -> None:
    old = _db_film().model_dump()
    db = MockCrawler(_db_film())
    crawlers = {DMM: MockCrawler(_complete()), BUS: MockCrawler(_complete()), DB: db}
    result = await _run(crawlers, cache={DB: old})
    assert db.fetch_calls == []
    assert DB in result.frozen_sites and result.skip_reasons[DB] == ON_DEMAND_NOT_TRIGGERED
    assert DB not in result.circuit_skipped_sites  # 没触发不是出了问题, 不进补抓清单
    assert DB not in result.rescue_sources and DB not in result.sites_queried and DB not in result.failed_sites
    assert _report(result)["status"] == "skipped" and _report(result)["reason"] == ON_DEMAND_NOT_TRIGGERED
    # 评分照常并入: 旧快照的评分 (4.5 / 5 -> 9.0) 与主来源一起进评分表, 综合评分不随触发与否来回变
    assert {s.site for s in result.metadata.scores} == {DMM, BUS, DB}
    assert next(s.score for s in result.metadata.scores if s.site == DB) == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_not_triggered_without_old_snapshot_just_skips() -> None:
    db = MockCrawler(_db_film())
    result = await _run({DMM: MockCrawler(_complete()), BUS: MockCrawler(_complete()), DB: db})
    assert db.fetch_calls == [] and result.skip_reasons[DB] == ON_DEMAND_NOT_TRIGGERED
    assert {s.site for s in result.metadata.scores} == {DMM, BUS}
    assert DB not in result.raw


@pytest.mark.asyncio
async def test_authority_without_result_triggers_and_report_says_why() -> None:
    db = MockCrawler(_db_film())
    result = await _run({DMM: MockCrawler(None), BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])), DB: db})
    assert db.fetch_calls == [NUMBER]
    assert "primary_missing" in _report(result)["triggers"]
    assert DB in result.rescue_sources and DB not in result.skip_reasons
    assert DB in result.raw and result.raw[DB]["_rescue"] is True
    # 采纳了评分 (评分人数留在快照里供综合评分用)
    assert next(s.score for s in result.metadata.scores if s.site == DB) == pytest.approx(9.0)
    assert result.raw[DB]["score_count"] == 120


@pytest.mark.asyncio
async def test_empty_thumb_triggers_and_only_empty_fields_are_filled() -> None:
    main = _complete(thumb_urls=[])
    db = MockCrawler(_db_film())
    result = await _run({DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db})
    assert db.fetch_calls == [NUMBER]
    assert "no_thumb" in _report(result)["triggers"]
    assert result.metadata.thumb_urls == ["http://db/t.jpg"]
    assert result.metadata.plot == "あらすじ" and result.metadata.extrafanart_urls[DMM] == ["http://dmm/e.jpg"]


@pytest.mark.asyncio
async def test_missing_plot_alone_does_not_request_a_site_that_cannot_fill_it() -> None:
    """触发了 (简介为空) 但 javdb 能补的字段都已有值: 记 nothing_to_fill, 不发请求; 旧快照照样冻结."""
    main = _complete(plot=None, tags=["ドラマ"])
    db = MockCrawler(_db_film())
    result = await _run({DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db})
    assert db.fetch_calls == []
    assert _report(result)["reason"] == "nothing_to_fill" and DB in result.frozen_sites


@pytest.mark.asyncio
async def test_score_alone_never_triggers() -> None:
    db = MockCrawler(_db_film())
    main = _complete(score=None, score_max=None)
    result = await _run({DMM: MockCrawler(main), BUS: MockCrawler(main), DB: db})
    assert db.fetch_calls == []
    assert result.metadata.scores == []


@pytest.mark.asyncio
async def test_costar_gap_does_not_trigger_an_on_demand_site() -> None:
    """名单只有一个独立来源撑着 (共演缺口) 会触发普通兜底来源, 但不触发按需站."""
    db, wb = MockCrawler(_db_film()), MockCrawler(_film(plot="存档简介"))
    result = await aggregate(
        SearchQuery(NUMBER),
        {DMM: MockCrawler(_complete()), DB: db, "avwiki": wb},
        _priority([DMM]),
        rescue_sites=["avwiki", DB],
        rescue_fields={**FIELDS, "avwiki": frozenset({MetadataField.PLOT, MetadataField.ACTORS})},
        on_demand_sites=frozenset({DB}),
        costar_supplement=True,
    )
    assert db.fetch_calls == []
    assert result.skip_reasons[DB] == ON_DEMAND_NOT_TRIGGERED
    assert wb.fetch_calls == [NUMBER]  # 共演缺口照常请求普通兜底来源


@pytest.mark.asyncio
async def test_disputed_identity_triggers_even_when_nothing_is_missing() -> None:
    """站级身份核对有 disputed: 需要第三方佐证, 即使没有空字段也请求按需站 (取回的快照留作佐证, 不补任何字段)."""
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
    query = SearchQuery("MIDV-023")
    crawlers = {"javdb2": MockCrawler(full[BUS]), BUS: MockCrawler(full[BUS]), DMM: MockCrawler(full[DMM])}
    base = await aggregate(query, crawlers, _priority(["javdb2", BUS, DMM]), costar_supplement=False)
    assert {item["site"] for item in base.identity_disputes} == {"javdb2", BUS}  # 构造出存疑的局面
    db = MockCrawler(full[DMM].model_copy(update={"score": 7.0, "score_max": 10.0}))
    result = await aggregate(
        query,
        {**crawlers, DB: db},
        _priority(["javdb2", BUS, DMM]),
        rescue_sites=frozenset({DB}),
        rescue_fields=FIELDS,
        on_demand_sites=frozenset({DB}),
        costar_supplement=False,
    )
    assert db.fetch_calls == ["MIDV-023"]
    assert "identity_unsettled" in _report(result)["triggers"]


@pytest.mark.asyncio
async def test_access_skips_inside_the_third_stage_are_frozen_with_their_reason() -> None:
    """触发了但站点被账号停用 / 预算拦下: 没发请求, 按冻结口径 (不算失败), 原因记进 skip_reasons, 补抓清单列为被跳过."""
    for reason, detail in (
        (FailureReason.ACCOUNT_SUSPENDED, ACCOUNT_SUSPENDED_DETAIL),
        (FailureReason.RATE_LIMITED, BUDGET_EXHAUSTED_DETAIL),
    ):

        class _Skipped:
            async def fetch(self, query: Any, options: Any = None, _r: Any = reason, _d: str = detail) -> Any:
                raise SourceError(_r, detail=_d)

        result = await _run(
            {DMM: MockCrawler(None), BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])), DB: _Skipped()},
        )
        assert result.skip_reasons[DB] == detail and DB in result.circuit_skipped_sites
        assert DB in result.frozen_sites and DB not in result.failed_sites
