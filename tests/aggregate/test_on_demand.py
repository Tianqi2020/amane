"""按需站 (``SiteConfig.on_demand``, 如 javdb) 在聚合第三段: 只有权威来源没有结果 / 关键字段有空 / 身份核对存疑时才请求;
没触发时旧快照冻结原样保留, 评分照常并入, 报告里写明请求或不请求的原因."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from amane.aggregate import aggregate, frozen_snapshots
from amane.aggregate.engine import ON_DEMAND_NOT_TRIGGERED, cache_only_sites
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.db.models import Metadata
from amane.enums import MetadataField
from amane.handlers.scrape import _drop_unrecorded_refs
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
    assert DB in result.raw and "_rescue" not in result.raw[DB]  # 按需站是主来源, 快照不打兜底标记 (照常当证据)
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
        costar_narrow=False,  # 旧行为: DMM 一个站点组撑着名单就算缺口 (收窄见 test_costar_gate)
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


OLD_TAGS, NEW_TAGS = ["旧タグ"], ["新タグ", "新タグ2"]


def _old_raw() -> dict[str, Any]:
    return {
        DB: _db_film(tags=OLD_TAGS, series="旧シリーズ", extrafanart=[]).model_dump()
    }  # 旧快照没有剧照: 剧照为空会触发按需站


async def _run_refresh(crawlers: dict, *, main: MediaMetadata | None = None) -> Any:
    """非缓存重刮: 库里的旧快照只经 frozen_snapshots 给到引擎 (前两段按需站只用它, 第三段才请求新数据)."""
    main = main or _film(thumb_urls=["http://bus/t.jpg"])  # 没简介: 触发按需站
    with frozen_snapshots(_old_raw()):
        return await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(main), BUS: MockCrawler(main), **crawlers},
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )


@pytest.mark.asyncio
async def test_old_snapshot_takes_part_in_the_field_chain_before_the_site_is_triggered() -> None:
    """前两段: 按需站的旧快照在字段链上 (标签 / 系列照常来自它), 但没发请求."""
    db = MockCrawler(_db_film())
    result = await _run_refresh({DB: db}, main=_complete())
    assert db.fetch_calls == []
    assert result.metadata.tags == OLD_TAGS and result.metadata.series == "旧シリーズ"
    assert result.metadata.field_sources["tags"] == DB and result.metadata.field_sources["series"] == DB


@pytest.mark.asyncio
async def test_triggered_site_replaces_the_old_snapshot_value_source_and_raw_agree() -> None:
    """H-1: 触发后取回新数据, 来源是这个站的字段整体换成新值, 库里的值、field_sources、raw 三者一致 (不是旧值署新快照的名)."""
    db = MockCrawler(_db_film(tags=NEW_TAGS, series="新シリーズ"))
    result = await _run_refresh({DB: db})
    assert db.fetch_calls == [NUMBER]
    meta = result.metadata
    assert meta.tags == NEW_TAGS and meta.series == "新シリーズ"
    assert meta.field_sources["tags"] == DB and meta.field_sources["series"] == DB
    assert result.raw[DB]["tags"] == NEW_TAGS and result.raw[DB]["series"] == "新シリーズ"
    assert "_rescue" not in result.raw[DB]
    assert _report(result)["status"] == "accepted" and "tags" in _report(result)["fields"]
    assert DB in result.rescue_accepted


@pytest.mark.asyncio
async def test_discarded_new_result_removes_the_fields_the_old_snapshot_gave() -> None:
    """H-1: 取回的新结果身份核对没过 (DISCARDED): 排除这个站, 它给过的字段 (旧快照的标签 / 系列) 重新取, 不再署它的名."""
    other = _db_film(tags=NEW_TAGS, release="2001-01-01", runtime=30, actors=["別人"], title="全然別の作品")
    result = await _run_refresh({DB: MockCrawler(other)})
    assert _report(result)["status"] == "discarded"
    meta = result.metadata
    assert DB not in meta.field_sources.values()
    assert meta.tags == [] and meta.series is None
    assert result.identity_raw[DB]["_identity"]["state"] == "excluded" and DB not in result.raw


@pytest.mark.asyncio
async def test_failed_request_keeps_the_old_snapshot_and_marks_it_stale_fallback() -> None:
    """H-1: 请求失败: 旧快照继续参与聚合 (值、来源不变), 记成沿用旧快照 (库里保留并打失败标记), 不进 failed."""

    class _Boom:
        async def fetch(self, query: Any, options: Any = None) -> Any:
            raise SourceError(FailureReason.TIMEOUT, detail="boom")

    result = await _run_refresh({DB: _Boom()})
    meta = result.metadata
    assert meta.tags == OLD_TAGS and meta.series == "旧シリーズ" and meta.field_sources["tags"] == DB
    assert DB in result.stale_fallback_sites and DB not in result.failed_sites
    assert result.raw[DB]["tags"] == OLD_TAGS


@pytest.mark.asyncio
async def test_budget_exhausted_with_old_snapshot_is_skipped_not_requested() -> None:
    """M-1: 第三段遇到预算用尽且有旧快照: 记 SKIPPED 与原因, 不当请求过 (不进 rescue_sources、没有触发原因、不叠 _rescue), 旧快照照旧参与."""

    class _Budget:
        async def fetch(self, query: Any, options: Any = None) -> Any:
            raise SourceError(FailureReason.RATE_LIMITED, detail=BUDGET_EXHAUSTED_DETAIL)

    result = await _run_refresh({DB: _Budget()})
    report = _report(result)
    assert report["status"] == "skipped" and report["reason"] == BUDGET_EXHAUSTED_DETAIL and report["triggers"] == []
    assert DB not in result.rescue_sources and DB in result.frozen_sites and DB in result.circuit_skipped_sites
    assert result.metadata.tags == OLD_TAGS and result.metadata.field_sources["tags"] == DB
    assert "_rescue" not in result.raw[DB] and "_identity" not in result.raw[DB]


def _marked_raw(state: str) -> dict[str, Any]:
    snap = _db_film(tags=OLD_TAGS, extrafanart=[]).model_dump()
    snap["_identity"] = {"state": state, "at": "2026-12-12T00:00:00+00:00", "details": {}}
    return {DB: snap}


async def _run_with_old(raw: dict[str, Any], db: Any) -> Any:
    with frozen_snapshots(raw):
        return await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(_complete()), BUS: MockCrawler(_complete()), DB: db},  # 权威来源齐全: 平时不会触发
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["held", "disputed", "demoted"])
async def test_snapshot_flagged_for_recheck_triggers_the_on_demand_site(state: str) -> None:
    """身份待审 / 存疑 / 降级标记的旧快照没进聚合: 即使权威来源齐全也触发一次复查, 并计入触发原因 stale_snapshot."""
    db = MockCrawler(_db_film())
    result = await _run_with_old(_marked_raw(state), db)
    assert db.fetch_calls == [NUMBER]
    assert _report(result)["triggers"] == ["stale_snapshot"]


@pytest.mark.asyncio
async def test_unflagged_snapshot_does_not_trigger_the_on_demand_site() -> None:
    db = MockCrawler(_db_film())
    result = await _run_with_old({DB: _db_film(tags=OLD_TAGS).model_dump()}, db)
    assert db.fetch_calls == [] and result.skip_reasons[DB] == ON_DEMAND_NOT_TRIGGERED


@pytest.mark.asyncio
async def test_reassembly_drops_external_ids_of_the_replaced_or_excluded_snapshot() -> None:
    """L-1: 通过核对时旧快照的 external_id 被新的取代 (不残留旧值); 被丢弃时被排除快照的 id 不残留."""
    old = {DB: _db_film(tags=OLD_TAGS, extrafanart=[], external_id="OLD-ID").model_dump()}
    with frozen_snapshots(old):
        accepted = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(_film()), BUS: MockCrawler(_film()), DB: MockCrawler(_db_film(external_id="NEW-ID"))},
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )
    assert accepted.metadata.external_ids[DB] == "NEW-ID"
    other = _db_film(external_id="OTHER-ID", release="2001-01-01", runtime=30, actors=["別人"], title="全然別の作品")
    with frozen_snapshots(old):
        discarded = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(_film()), BUS: MockCrawler(_film()), DB: MockCrawler(other)},
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )
    assert _report(discarded)["status"] == "discarded" and DB not in discarded.metadata.external_ids


@pytest.mark.asyncio
async def test_clue_mismatch_from_the_new_result_does_not_retain_the_old_snapshot() -> None:
    """L-4: 按需站的新结果与线索 (hint) 对不上: 不沿用旧快照 (不进 stale_fallback), 旧快照给过的字段重新取."""
    from amane.crawlers.models import SearchHint

    hint_query = SearchQuery(NUMBER, hint=SearchHint(year=2018))
    with frozen_snapshots(_old_raw()):
        result = await aggregate(
            hint_query,
            {
                DMM: MockCrawler(None),
                BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])),
                DB: MockCrawler(_db_film(tags=NEW_TAGS, release="2001-01-01")),
            },
            _priority([DMM, BUS, DB]),
            rescue_sites=frozenset({DB}),
            rescue_fields=FIELDS,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )
    assert DB not in result.stale_fallback_sites
    assert DB not in result.metadata.field_sources.values()


@pytest.mark.asyncio
async def test_reassembly_does_not_record_refs_of_an_unadopted_rescue_site() -> None:
    """按需站取回数据后重拼: 本次请求到、没采用的兜底站不记外部编号与网址, 和离线重算 (只读快照) 结果一致."""
    wb = MockCrawler(
        _film(external_id="wb-1", source_url="https://wiki.example.test/1", thumb_urls=["http://wb/t.jpg"])
    )
    crawlers = {DMM: MockCrawler(None), BUS: MockCrawler(_film()), DB: MockCrawler(_db_film()), "avwiki": wb}

    async def run(cache: dict | None = None, offline: bool = False) -> Any:
        with cache_only_sites({DMM, BUS, DB, "avwiki"} if offline else ()):
            return await aggregate(
                SearchQuery(NUMBER),
                crawlers,
                _priority([DMM, BUS]),
                cache=cache,
                rescue_sites=[DB, "avwiki"],
                rescue_fields={**FIELDS, "avwiki": frozenset({MetadataField.THUMB_URLS})},
                on_demand_sites=frozenset({DB}),
                costar_supplement=False,
            )

    online = await run()
    assert wb.fetch_calls == [NUMBER] and online.metadata.thumb_urls == ["http://db/t.jpg"]
    assert "avwiki" not in online.rescue_accepted
    assert "avwiki" not in online.metadata.external_ids and "avwiki" not in online.metadata.source_urls
    replay = await run(cache=online.raw, offline=True)
    assert replay.metadata.external_ids == online.metadata.external_ids
    assert replay.metadata.source_urls == online.metadata.source_urls
    # 重算时这个兜底站根本没被请求到: 照库内快照补记的, 库里原来没记着就去掉, 记着的 (当初采用过) 留下
    with cache_only_sites({DMM, BUS, DB, "avwiki"}):
        skipped = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, BUS]),
            cache=online.raw,
            on_demand_sites=frozenset({DB}),
            costar_supplement=False,
        )
    assert "avwiki" in skipped.kept_ref_keys and "avwiki" in skipped.metadata.source_urls
    stored = Metadata(number=NUMBER, source_urls=dict(online.metadata.source_urls), external_ids={})
    _drop_unrecorded_refs(skipped, stored)
    assert "avwiki" not in skipped.metadata.source_urls and "avwiki" not in skipped.metadata.external_ids
    skipped.metadata.source_urls["avwiki"] = "https://wiki.example.test/1"
    _drop_unrecorded_refs(skipped, Metadata(number=NUMBER, source_urls=dict(skipped.metadata.source_urls)))
    assert "avwiki" in skipped.metadata.source_urls
