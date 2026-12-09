"""聚合第三段 (兜底来源): 触发条件、身份核对、只补空字段、失败不影响前两段."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.fallback import (
    FallbackReason,
    FallbackTrigger,
    judge_fallback,
    missing_fields,
    primary_missing,
    resolved_view,
    triggers,
)
from amane.aggregate.identity import AUTHORITATIVE_SITES, Dimension, build_views
from amane.aggregate.models import AggregatedMetadata
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField
from tests.aggregate.test_engine import FailingCrawler, MockCrawler, RecordingCrawler

DMM, DB, BUS, WB, WBO = "dmm", "javdb", "javbus", "wayback_dmm", "wayback_official"
NUMBER = "TST-123"
TITLE = "朝の散歩と夏の約束"
ACTRESS = "試験花子"


def _film(**kw: object) -> MediaMetadata:
    """同一部片在各站的公共部分 (日期 / 时长 / 演员 / 标题); 个别字段按需覆盖."""
    base: dict[str, object] = {
        "number": NUMBER,
        "title": TITLE,
        "release": "2018-08-19",
        "runtime": 148,
        "actors": [ACTRESS],
    }
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


def _full_dmm() -> MediaMetadata:
    return _film(
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
    )


def _archived(**kw: object) -> MediaMetadata:
    return _film(
        plot="存档里的あらすじ",
        series="存档シリーズ",
        tags=["ドラマ"],
        poster_urls=["http://wb/p.jpg"],
        thumb_urls=["http://wb/t.jpg"],
        extrafanart=["http://wb/e1.jpg", "http://wb/e2.jpg"],
        source_url="https://www.dmm.co.jp/x",
        **kw,
    )


def _priority(sites: list[str]) -> defaultdict:
    return defaultdict(lambda: list(sites))


async def _run(crawlers: dict, *, cache: dict | None = None, route: list[str] | None = None):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority(route or [DMM, DB, BUS, WB]),
        cache=cache,
        fallback_sites=frozenset({WB}),
    )


def _gone_dmm_crawlers(fallback: object) -> dict:
    """DMM 搜不到, javdb / javbus 有日期 / 时长 / 演员, 但没有简介与剧照."""
    return {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(thumb_urls=["http://db/t.jpg"])),
        BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])),
        WB: fallback,
    }


class TestTriggers:
    def test_primary_missing(self) -> None:
        chain = [(DB, DB), (DMM, DMM), (BUS, BUS)]
        assert primary_missing(chain, {DB: _film(), DMM: None, BUS: _film()}, AUTHORITATIVE_SITES)
        assert not primary_missing(chain, {DB: _film(), DMM: _film(), BUS: None}, AUTHORITATIVE_SITES)

    def test_primary_is_the_first_authoritative_site_of_the_route(self) -> None:
        # 路由里 mgstage 排在 dmm 前: 只看 mgstage.
        chain = [("mgstage", "mgstage"), (DMM, DMM)]
        assert primary_missing(chain, {"mgstage": None, DMM: _film()}, AUTHORITATIVE_SITES)

    def test_multi_language_nodes_of_one_site(self) -> None:
        chain = [("r18dev", "r18dev:jp"), ("r18dev", "r18dev:zh_cn")]
        assert not primary_missing(chain, {"r18dev:jp": None, "r18dev:zh_cn": _film()}, AUTHORITATIVE_SITES)

    def test_route_without_authoritative_site_never_triggers_on_primary(self) -> None:
        assert not primary_missing([(DB, DB), (BUS, BUS)], {DB: None, BUS: None}, AUTHORITATIVE_SITES)

    def test_missing_fields(self) -> None:
        empty = AggregatedMetadata(number=NUMBER)
        assert set(missing_fields(empty)) == {
            FallbackTrigger.NO_PLOT,
            FallbackTrigger.NO_POSTER,
            FallbackTrigger.NO_THUMB,
            FallbackTrigger.NO_EXTRAFANART,
            FallbackTrigger.NO_ACTORS,
        }
        full = AggregatedMetadata(
            number=NUMBER,
            plot="x",
            poster_urls=["p"],
            thumb_urls=["t"],
            extrafanart_urls={DMM: ["e"]},
            actors=_film().actors,
        )
        assert missing_fields(full) == []
        # 剧照字典里只有空列表也算空.
        full.extrafanart_urls = {DMM: []}
        assert missing_fields(full) == [FallbackTrigger.NO_EXTRAFANART]

    def test_nothing_missing_and_primary_present_means_no_trigger(self) -> None:
        full = AggregatedMetadata(
            number=NUMBER,
            plot="x",
            poster_urls=["p"],
            thumb_urls=["t"],
            extrafanart_urls={DMM: ["e"]},
            actors=_film().actors,
        )
        assert triggers(full, [(DMM, DMM)], {DMM: _film()}, AUTHORITATIVE_SITES) == []


class TestJudge:
    def _refs(self):
        return build_views([(DB, _film()), (BUS, _film())])

    def test_same_film(self) -> None:
        verdict = judge_fallback(WB, _archived(), self._refs())
        assert verdict.accepted and verdict.reason is None
        assert {Dimension.DATE, Dimension.RUNTIME, Dimension.ACTORS} <= set(verdict.agree)

    def test_dates_are_judged_by_the_identity_tolerance(self) -> None:
        # 实体版与配信日相差几周仍算一致 (沿用站级核对的容差).
        verdict = judge_fallback(WB, _archived(release="2018-09-20"), self._refs())
        assert verdict.accepted

    def test_different_film_is_rejected_with_conflicts(self) -> None:
        other = _archived(release="2013-02-01", runtime=90, actors=["別人"])
        verdict = judge_fallback(WB, other, self._refs())
        assert not verdict.accepted
        assert verdict.reason is FallbackReason.CONFLICT
        assert {Dimension.DATE, Dimension.RUNTIME, Dimension.ACTORS} <= set(verdict.conflict)
        assert set(verdict.conflicts_with) == {DB, BUS}

    def test_single_conflicting_dimension_is_rejected_too(self) -> None:
        verdict = judge_fallback(WB, _archived(runtime=60), self._refs())
        assert not verdict.accepted and verdict.reason is FallbackReason.CONFLICT

    def test_fewer_than_two_comparable_dimensions_is_unsure(self) -> None:
        only_date = MediaMetadata(number=NUMBER, release="2018-08-19", plot="x")
        verdict = judge_fallback(WB, only_date, self._refs())
        assert not verdict.accepted
        assert verdict.reason is FallbackReason.UNSURE
        assert verdict.agree == (Dimension.DATE,)

    def test_nothing_comparable_has_no_reference(self) -> None:
        verdict = judge_fallback(WB, MediaMetadata(number=NUMBER, plot="x"), self._refs())
        assert not verdict.accepted and verdict.reason is FallbackReason.NO_REFERENCE

    def test_no_references(self) -> None:
        verdict = judge_fallback(WB, _archived(), [])
        assert not verdict.accepted and verdict.reason is FallbackReason.NO_REFERENCE

    def test_resolved_view_stands_in_without_a_main_group(self) -> None:
        resolved = AggregatedMetadata(
            number=NUMBER, title=TITLE, release="2018-08-19", runtime=148, actors=_film().actors
        )
        assert judge_fallback(WB, _archived(), resolved_view(resolved)).accepted
        assert resolved_view(AggregatedMetadata(number=NUMBER)) == []

    def test_exclusion_record_carries_the_reason_and_is_not_a_review_item(self) -> None:
        verdict = judge_fallback(WB, _archived(release="2013-02-01", runtime=90), self._refs())
        record = verdict.to_exclusion().to_dict()
        assert record["site"] == WB
        assert record["reason"] == "fallback_conflict"
        assert record["needs_review"] is False
        assert set(record["conflicts_with"]) == {DB, BUS}
        assert "date" in record["dimensions"]


class TestEngineThirdPhase:
    @pytest.mark.asyncio
    async def test_triggered_when_primary_missing_and_only_fills_empty_fields(self) -> None:
        fallback = RecordingCrawler(_archived())
        result = await _run(_gone_dmm_crawlers(fallback))
        meta = result.metadata
        assert len(fallback.queries) == 1
        # 兜底拿到的是前两段的已定值 (只读), 官网类来源靠它按片商别名路由.
        assert fallback.partials[0] is not None
        # 空字段补上, 来源标站名.
        assert meta.plot == "存档里的あらすじ"
        assert meta.field_sources["plot"] == WB
        assert meta.series == "存档シリーズ" and meta.field_sources["series"] == WB
        assert meta.tags == ["ドラマ"]
        assert meta.extrafanart_urls == {WB: ["http://wb/e1.jpg", "http://wb/e2.jpg"]}
        assert meta.poster_urls == ["http://wb/p.jpg"]
        # 已有值不覆盖: 标题 / 日期 / 时长 / 演员 / 缩略图仍是前两段的.
        assert meta.field_sources["title"] == DB
        assert meta.field_sources["release"] == DB
        assert meta.field_sources["runtime"] == DB
        assert meta.field_sources["actors"] == DB
        assert meta.thumb_urls == ["http://db/t.jpg", "http://bus/t.jpg"]
        # raw 照常存 (键为来源名), 来源链接留着.
        assert WB in result.raw
        assert meta.source_urls[WB] == "https://www.dmm.co.jp/x"
        assert not result.excluded_sources
        assert result.sites_queried[-1] == WB

    @pytest.mark.asyncio
    async def test_not_triggered_when_nothing_is_missing(self) -> None:
        fallback = MockCrawler(_archived())
        crawlers = {DMM: MockCrawler(_full_dmm()), DB: MockCrawler(_film()), BUS: MockCrawler(_film()), WB: fallback}
        result = await _run(crawlers)
        assert fallback.fetch_calls == []
        assert WB not in result.sites_queried and WB not in result.raw
        assert result.metadata.plot == "あらすじ"

    @pytest.mark.asyncio
    async def test_triggered_by_an_empty_key_field_even_if_primary_present(self) -> None:
        no_fanart = _full_dmm().model_copy(update={"extrafanart": []})
        fallback = MockCrawler(_archived())
        crawlers = {DMM: MockCrawler(no_fanart), DB: MockCrawler(_film()), BUS: MockCrawler(_film()), WB: fallback}
        result = await _run(crawlers)
        assert len(fallback.fetch_calls) == 1
        assert result.metadata.extrafanart_urls == {WB: ["http://wb/e1.jpg", "http://wb/e2.jpg"]}
        # 只补空: DMM 的简介与封面保持, 不被存档版本覆盖 / 追加.
        assert result.metadata.plot == "あらすじ"
        assert result.metadata.poster_urls == ["http://dmm/p.jpg"]
        assert result.metadata.field_sources["plot"] == DMM

    @pytest.mark.asyncio
    async def test_different_film_is_discarded_and_logged(self) -> None:
        other = _archived(actors=["別人"]).model_copy(update={"release": "2013-02-01", "runtime": 90})
        result = await _run(_gone_dmm_crawlers(MockCrawler(other)))
        meta = result.metadata
        assert meta.plot is None and meta.series is None
        assert meta.extrafanart_urls == {}
        assert WB not in result.raw  # 丢弃的不进 raw, 下游按 raw 现算的路径不会带回来
        assert [item["site"] for item in result.excluded_sources] == [WB]
        record = result.excluded_sources[0]
        assert record["reason"] == "fallback_conflict"
        assert record["needs_review"] is False
        assert not result.identity_disputes
        # 前两段的结果不受影响.
        assert meta.title == TITLE and meta.field_sources["title"] == DB

    @pytest.mark.asyncio
    async def test_unsure_result_is_discarded(self) -> None:
        sparse = MediaMetadata(number=NUMBER, release="2018-08-19", plot="只有日期可比")
        result = await _run(_gone_dmm_crawlers(MockCrawler(sparse)))
        assert result.metadata.plot is None
        assert result.excluded_sources[0]["reason"] == "fallback_unsure"

    @pytest.mark.asyncio
    async def test_no_reference_at_all_discards(self) -> None:
        crawlers = {DMM: MockCrawler(None), DB: MockCrawler(None), BUS: MockCrawler(None), WB: MockCrawler(_archived())}
        result = await _run(crawlers)
        assert result.metadata.plot is None
        assert [item["reason"] for item in result.excluded_sources] == ["fallback_no_reference"]

    @pytest.mark.asyncio
    async def test_no_main_group_compares_with_resolved_scalars(self) -> None:
        # 两个聚合站互相对不上 (平票) -> 没有主群; 参照改用已定值的标量, 同一片仍可采用.
        a = _film(release="2018-08-19", runtime=148)
        b = _film(release="2012-01-01", runtime=60, actors=["別人"])
        crawlers = {DMM: MockCrawler(None), DB: MockCrawler(a), BUS: MockCrawler(b), WB: MockCrawler(_archived())}
        result = await _run(crawlers)
        assert result.metadata.plot == "存档里的あらすじ"
        assert not result.excluded_sources or all(item["site"] != WB for item in result.excluded_sources)

    @pytest.mark.asyncio
    async def test_fallback_failure_leaves_first_two_phases_intact(self) -> None:
        crawlers = _gone_dmm_crawlers(FailingCrawler())
        result = await _run(crawlers)
        assert result.metadata.title == TITLE
        assert result.metadata.thumb_urls == ["http://db/t.jpg", "http://bus/t.jpg"]
        assert WB in result.failed_sites and WB in result.sites_queried
        assert WB not in result.raw
        assert not result.excluded_sources

    @pytest.mark.asyncio
    async def test_fallback_returning_nothing_is_just_a_failed_site(self) -> None:
        result = await _run(_gone_dmm_crawlers(MockCrawler(None)))
        assert WB in result.failed_sites
        assert result.metadata.field_sources["title"] == DB

    @pytest.mark.asyncio
    async def test_cached_snapshot_is_reused_without_a_request(self) -> None:
        fallback = MockCrawler(_archived())
        cache = {WB: _archived().model_dump()}
        result = await _run(_gone_dmm_crawlers(fallback), cache=cache)
        assert fallback.fetch_calls == []
        assert result.metadata.plot == "存档里的あらすじ"
        assert result.metadata.field_sources["plot"] == WB

    @pytest.mark.asyncio
    async def test_fallback_is_not_on_any_field_chain_and_never_excludes_others(self) -> None:
        # 兜底站判为不同片时, 前两段的站一个也不会被排除 (不参与权威锚).
        other = _archived().model_copy(update={"release": "2013-02-01", "runtime": 90, "actors": []})
        result = await _run(_gone_dmm_crawlers(MockCrawler(other)))
        assert {item["site"] for item in result.excluded_sources} == {WB}
        assert set(result.raw) == {DB, BUS}

    @pytest.mark.asyncio
    async def test_unrouted_fallback_is_skipped_silently(self) -> None:
        class Picky(MockCrawler):
            def accepts(self, query) -> bool:
                return False

        fallback = Picky(_archived())
        result = await _run(_gone_dmm_crawlers(fallback))
        assert fallback.fetch_calls == []
        assert WB not in result.sites_queried and WB not in result.failed_sites

    @pytest.mark.asyncio
    async def test_without_fallback_sites_the_route_is_unchanged(self) -> None:
        # 不声明兜底站时, 同一个站按普通来源进字段链 (向后兼容: 老调用方的行为不变).
        crawlers = _gone_dmm_crawlers(MockCrawler(_archived()))
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS, WB]))
        assert WB in result.raw
        assert result.metadata.field_sources["plot"] == WB

    @pytest.mark.asyncio
    async def test_second_fallback_is_skipped_once_key_fields_are_filled(self) -> None:
        first, second = MockCrawler(_archived()), MockCrawler(_archived())
        crawlers = {**_gone_dmm_crawlers(first), WBO: second}
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB, BUS, WB, WBO]),
            fallback_sites=frozenset({WB, WBO}),
        )
        assert len(first.fetch_calls) == 1
        assert second.fetch_calls == []
        assert result.metadata.field_sources["plot"] == WB

    @pytest.mark.asyncio
    async def test_second_fallback_runs_when_the_first_leaves_gaps(self) -> None:
        first = MockCrawler(_film(plot=None, thumb_urls=["http://wb/t.jpg"]))
        second = MockCrawler(_archived())
        crawlers = {**_gone_dmm_crawlers(first), WBO: second}
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB, BUS, WB, WBO]),
            fallback_sites=frozenset({WB, WBO}),
        )
        assert len(first.fetch_calls) == 1 and len(second.fetch_calls) == 1
        assert result.metadata.field_sources["plot"] == WBO

    @pytest.mark.asyncio
    async def test_field_blacklist_applies_to_fallback_sources(self) -> None:
        # 用户在字段黑名单里把兜底站从简介 / 剧照 / 封面上去掉: 第三段也不能用它补这几项, 其余字段照补.
        priority = _priority([DMM, DB, BUS, WB])
        for field in (MetadataField.PLOT, MetadataField.EXTRAFANART, MetadataField.POSTER_URLS):
            priority[field] = [DMM, DB, BUS]
        result = await aggregate(
            SearchQuery(NUMBER),
            _gone_dmm_crawlers(MockCrawler(_archived())),
            priority,
            fallback_sites=frozenset({WB}),
        )
        meta = result.metadata
        assert meta.plot is None and "plot" not in meta.field_sources
        assert meta.extrafanart_urls == {}
        assert meta.poster_urls == []
        assert meta.series == "存档シリーズ" and meta.field_sources["series"] == WB

    @pytest.mark.asyncio
    async def test_fallback_site_blacklisted_on_every_field_is_not_requested(self) -> None:
        fallback = MockCrawler(_archived())
        result = await aggregate(
            SearchQuery(NUMBER),
            _gone_dmm_crawlers(fallback),
            _priority([DMM, DB, BUS]),
            fallback_sites=frozenset({WB}),
        )
        assert fallback.fetch_calls == []
        assert WB not in result.sites_queried

    @pytest.mark.asyncio
    async def test_unexpected_error_in_the_third_phase_is_contained(self) -> None:
        # 第三段自身的意外 (不是来源请求失败) 只记日志: 前两段的取值、raw 与 failed 原样.
        class Broken(MockCrawler):
            def accepts(self, query) -> bool:
                raise RuntimeError("boom")

        fallback = Broken(_archived())
        result = await _run(_gone_dmm_crawlers(fallback))
        assert fallback.fetch_calls == []
        assert result.metadata.title == TITLE and result.metadata.field_sources["title"] == DB
        assert result.metadata.plot is None
        assert set(result.raw) == {DB, BUS}
        assert result.failed_sites == [DMM]
        assert WB not in result.sites_queried
