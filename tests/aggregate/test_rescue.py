"""聚合第三段 (兜底来源): 触发条件、身份核对、只补空字段、失败不影响前两段."""

import asyncio
from collections import defaultdict

import pytest

from amane.aggregate import ALL_FIELDS, aggregate, engine
from amane.aggregate.identity import AUTHORITATIVE_SITES, Dimension, FileWitness, build_views
from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.rescue import (
    RescueReason,
    RescueTrigger,
    empty_fields,
    has_exact_archive_cid,
    judge_rescue,
    judge_without_reference,
    missing_fields,
    primary_missing,
    resolved_view,
    triggers,
)
from amane.aggregate.stale import is_rescue_rejudgeable
from amane.crawlers.models import FileDuration, FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, Language, MetadataField
from amane.net.errors import FailureReason, SourceError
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
        rescue_sites=frozenset({WB}),
    )


def _gone_dmm_crawlers(rescue: object) -> dict:
    """DMM 搜不到, javdb / javbus 有日期 / 时长 / 演员, 但没有简介与剧照."""
    return {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(thumb_urls=["http://db/t.jpg"])),
        BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])),
        WB: rescue,
    }


class TestTriggers:
    def test_primary_missing(self) -> None:
        chain = [(DB, DB), (DMM, DMM), (BUS, BUS)]
        assert primary_missing(chain, {DB: _film(), DMM: None, BUS: _film()}, AUTHORITATIVE_SITES)
        # 被番号前缀路由跳过 (没请求) 的权威站不算「没结果」, 也不当第一个权威站.
        assert not primary_missing(chain, {DB: _film(), DMM: None, BUS: _film()}, AUTHORITATIVE_SITES, skipped={DMM})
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
            RescueTrigger.NO_PLOT,
            RescueTrigger.NO_POSTER,
            RescueTrigger.NO_THUMB,
            RescueTrigger.NO_EXTRAFANART,
            RescueTrigger.NO_ACTORS,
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
        assert missing_fields(full) == [RescueTrigger.NO_EXTRAFANART]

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
        verdict = judge_rescue(WB, _archived(), self._refs())
        assert verdict.accepted and verdict.reason is None
        assert {Dimension.DATE, Dimension.RUNTIME, Dimension.ACTORS} <= set(verdict.agree)

    def test_dates_are_judged_by_the_identity_tolerance(self) -> None:
        # 实体版与配信日相差几周仍算一致 (沿用站级核对的容差).
        verdict = judge_rescue(WB, _archived(release="2018-09-20"), self._refs())
        assert verdict.accepted

    def test_different_film_is_rejected_with_conflicts(self) -> None:
        other = _archived(release="2013-02-01", runtime=90, actors=["別人"])
        verdict = judge_rescue(WB, other, self._refs())
        assert not verdict.accepted
        assert verdict.reason is RescueReason.CONFLICT
        assert {Dimension.DATE, Dimension.RUNTIME, Dimension.ACTORS} <= set(verdict.conflict)
        assert set(verdict.conflicts_with) == {DB, BUS}

    def _other_film(self, **kw: object) -> MediaMetadata:
        base: dict[str, object] = {"release": "2021-03-01", "runtime": 90, "actors": ["別人"]}
        base.update(kw)
        return _film(**base)

    def test_reference_that_conflicts_with_the_other_references_is_not_a_conflict(self) -> None:
        # 一个参照 (再贩页) 与别的参照互相冲突、只有它与兜底结果冲突: 它是离群的, 不算冲突 (多数口径).
        refs = build_views([(DB, self._other_film()), (BUS, _film()), (DMM, _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert verdict.accepted and verdict.reason is None
        assert verdict.conflict == ()
        assert verdict.discounted == (DB,)

    def test_authoritative_reference_is_never_an_outlier(self) -> None:
        # 存疑的权威站 (dmm) 说的是另一部片, 两个聚合站 (不同站点组) 与兜底结果一致: 权威站不能被两个聚合站判成离群, 冲突照算.
        refs = build_views([(DMM, self._other_film()), (DB, _film()), (BUS, _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT
        assert verdict.discounted == ()

    def test_outlier_must_itself_conflict_with_an_authoritative_anchor(self) -> None:
        # 与兜底结果一致的参照里没有权威站 (两个聚合站): 再贩页与它们冲突也不算离群; 但它只是一个非权威站, 少数的一票不否决 (记 outvoted).
        refs = build_views([(DB, _film()), (BUS, _film()), ("javlibrary", self._other_film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert verdict.discounted == ()
        assert verdict.accepted and verdict.outvoted == ("javlibrary",)
        assert verdict.basis()["outvoted"] == ["javlibrary"]

    def test_conflicting_reference_without_majority_against_it_still_conflicts(self) -> None:
        # 一票对一票、冲突方不是权威站: 一个非权威参照不能否决 (不是离群, 是被压过).
        refs = build_views([(DB, self._other_film()), (BUS, _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert verdict.accepted and verdict.outvoted == (DB,)
        assert verdict.discounted == ()

    def test_tie_with_an_authoritative_reference_on_the_conflict_side_excludes(self) -> None:
        refs = build_views([(DMM, self._other_film()), (BUS, _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT

    def test_more_conflicting_groups_than_agreeing_groups_exclude(self) -> None:
        refs = build_views([(DB, self._other_film()), ("javlibrary", self._other_film()), (BUS, _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT

    def test_reference_without_data_on_the_conflicting_dimension_does_not_back_the_candidate(self) -> None:
        # 参照只在演员上与兜底结果一致、没有日期: 日期上与兜底结果冲突的那一个参照无人反驳, 照样排除.
        refs = build_views(
            [
                (DB, MediaMetadata(number=NUMBER, actors=[FilmActor(name=ACTRESS)], title=TITLE)),
                ("javlibrary", _film(release="2013-02-01")),
            ]
        )
        verdict = judge_rescue(WB, _archived(), refs)
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT

    def test_conflicting_references_of_one_group_do_not_outvote(self) -> None:
        # 与兜底结果一致的参照只有一个站点组 (dmm 与 r18dev 同源): 一组对一组, 冲突方 (javdb) 不是权威站, 不否决.
        refs = build_views([(DB, self._other_film()), (DMM, _film()), ("r18dev", _film())])
        verdict = judge_rescue(WB, _archived(), refs)
        assert verdict.accepted and verdict.outvoted == (DB,)

    def test_reference_conflicting_only_with_the_candidate_keeps_the_conflict(self) -> None:
        # 与兜底结果冲突的参照, 与一致的那几个参照并不冲突: 是兜底结果自己不对, 不能免.
        refs = build_views([(DB, _film()), (BUS, _film()), (DMM, _film())])
        verdict = judge_rescue(WB, _archived(release="2013-02-01", runtime=90, actors=["別人"]), refs)
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT

    def test_single_conflicting_dimension_is_rejected_too(self) -> None:
        verdict = judge_rescue(WB, _archived(runtime=60), self._refs())
        assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT

    def test_fewer_than_two_comparable_dimensions_is_unsure(self) -> None:
        only_date = MediaMetadata(number=NUMBER, release="2018-08-19", plot="x")
        verdict = judge_rescue(WB, only_date, self._refs())
        assert not verdict.accepted
        assert verdict.reason is RescueReason.UNSURE
        assert verdict.agree == (Dimension.DATE,)

    @pytest.mark.parametrize(
        ("reference", "candidate", "accepted"),
        [
            ("人間家畜牧場", "人間家畜牧場", True),
            ("人間家畜牧場", "人間家畜牧場 日本唯一の施設", True),  # 系列页的标题后面跟着副标题
            ("美人女将 凌辱接待11 某人", "美人女将 凌辱接待 11", True),
            ("美人女将 凌辱接待1", "美人女将 凌辱接待 11", False),  # 卷号不同
            ("人間家畜牧場", "番外編 人間家畜牧場", False),
            ("牧場記", "牧場記 続編", False),  # 太短
        ],
    )
    def test_same_day_and_same_kanji_title_is_the_same_film(
        self, reference: str, candidate: str, accepted: bool
    ) -> None:
        # 纯汉字标题不参与 compare_views 的标题比对 (假名不够), 只剩日期一致: 与同日参照的标题相同时算标题也一致 (SDMS-608).
        refs = build_views([(DMM, _film(title=reference, release="2018-08-19"))])
        verdict = judge_rescue(WB, MediaMetadata(number=NUMBER, title=candidate, release="2018-08-19"), refs)
        assert verdict.accepted is accepted
        assert verdict.agree == ((Dimension.DATE, Dimension.TITLE) if accepted else (Dimension.DATE,))
        assert verdict.comparisons[DMM]["agree"] == [str(d) for d in verdict.agree]

    def test_same_kanji_title_without_the_same_day_is_still_unsure(self) -> None:
        refs = build_views([(DMM, _film(title="人間家畜牧場", release=None))])
        assert not judge_rescue(
            WB, MediaMetadata(number=NUMBER, title="人間家畜牧場", release="2018-08-19"), refs
        ).accepted

    def test_nothing_comparable_has_no_reference(self) -> None:
        verdict = judge_rescue(WB, MediaMetadata(number=NUMBER, plot="x"), self._refs())
        assert not verdict.accepted and verdict.reason is RescueReason.NO_REFERENCE

    def test_no_references(self) -> None:
        verdict = judge_rescue(WB, _archived(), [])
        assert not verdict.accepted and verdict.reason is RescueReason.NO_REFERENCE

    def test_resolved_view_stands_in_without_a_main_group(self) -> None:
        resolved = AggregatedMetadata(
            number=NUMBER, title=TITLE, release="2018-08-19", runtime=148, actors=_film().actors
        )
        assert judge_rescue(WB, _archived(), resolved_view(resolved)).accepted
        assert resolved_view(AggregatedMetadata(number=NUMBER)) == []

    def test_exclusion_record_carries_the_reason_and_is_not_a_review_item(self) -> None:
        verdict = judge_rescue(WB, _archived(release="2013-02-01", runtime=90), self._refs())
        record = verdict.to_exclusion().to_dict()
        assert record["site"] == WB
        assert record["reason"] == "rescue_conflict"
        assert record["needs_review"] is False
        assert set(record["conflicts_with"]) == {DB, BUS}
        assert "date" in record["dimensions"]

    @pytest.mark.parametrize(
        ("refs", "rescue", "accepted", "conflict", "conflicts_with"),
        [
            # 同一部片的参照之间日期本来就不一致 (DMM 只剩后来的配信日, 镜像留着实体版日期): 与实体版一致就不算日期冲突.
            ("dates", {"release": "2018-08-19"}, True, set(), set()),
            ("dates", {"release": "2018-09-20", "runtime": 147}, True, set(), set()),
            # 片长同理 (DVD 与配信片长).
            ("runtimes", {"runtime": 180}, True, set(), set()),
            # 与所有参照都冲突的维度照旧算冲突, 冲突站只记真冲突的那些.
            ("dates", {"release": "2013-02-01"}, False, {Dimension.DATE}, {DMM, "r18dev"}),
            ("dates", {"runtime": 60}, False, {Dimension.RUNTIME}, {DMM, "r18dev"}),
            # 参照本身是两部片 (日期、片长都对不上): 与其中一个一致不能抵消与另一个的冲突.
            ("different", {}, False, {Dimension.DATE, Dimension.RUNTIME}, {"r18dev"}),
        ],
    )
    def test_dimension_agreeing_with_a_corroborated_reference_is_not_a_conflict(
        self, refs: str, rescue: dict[str, object], accepted: bool, conflict: set[Dimension], conflicts_with: set[str]
    ) -> None:
        dmm, mirror = {
            "dates": (_film(release=None, release_digital="2020-02-01"), _film()),
            "runtimes": (_film(runtime=180), _film()),
            "different": (_film(), _film(release="2013-02-01", runtime=90)),
        }[refs]
        verdict = judge_rescue(WB, _archived(**rescue), build_views([(DMM, dmm), ("r18dev", mirror)]))
        assert verdict.accepted is accepted
        assert set(verdict.conflict) == conflict
        assert set(verdict.conflicts_with) == conflicts_with
        assert {d for c in verdict.comparisons.values() for d in c["conflict"]} == {str(d) for d in conflict}


class TestEngineThirdPhase:
    @pytest.mark.asyncio
    async def test_triggered_when_primary_missing_and_only_fills_empty_fields(self) -> None:
        rescue = RecordingCrawler(_archived())
        result = await _run(_gone_dmm_crawlers(rescue))
        meta = result.metadata
        assert len(rescue.queries) == 1
        # 兜底拿到的是前两段的已定值 (只读), 官网类来源靠它按片商别名路由.
        assert rescue.partials[0] is not None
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
        rescue = MockCrawler(_archived())
        crawlers = {DMM: MockCrawler(_full_dmm()), DB: MockCrawler(_film()), BUS: MockCrawler(_film()), WB: rescue}
        result = await _run(crawlers)
        assert rescue.fetch_calls == []
        assert WB not in result.sites_queried and WB not in result.raw
        assert result.metadata.plot == "あらすじ"

    @pytest.mark.asyncio
    async def test_triggered_by_an_empty_key_field_even_if_primary_present(self) -> None:
        no_fanart = _full_dmm().model_copy(update={"extrafanart": []})
        rescue = MockCrawler(_archived())
        crawlers = {DMM: MockCrawler(no_fanart), DB: MockCrawler(_film()), BUS: MockCrawler(_film()), WB: rescue}
        result = await _run(crawlers)
        assert len(rescue.fetch_calls) == 1
        assert result.metadata.extrafanart_urls == {WB: ["http://wb/e1.jpg", "http://wb/e2.jpg"]}
        # 只补空: DMM 的简介与封面保持, 不被存档版本覆盖 / 追加.
        assert result.metadata.plot == "あらすじ"
        assert result.metadata.poster_urls == ["http://dmm/p.jpg"]
        assert result.metadata.field_sources["plot"] == DMM

    @pytest.mark.asyncio
    async def test_rescue_stills_appended_as_download_fallback(self) -> None:
        """剧照已有、因别的字段 (简介) 空而走了兜底: 兜底站的剧照排在最后作下载兜底, 已有的顺序与来源不变 (Q46)."""
        no_plot = _full_dmm().model_copy(update={"plot": None})
        rescue = MockCrawler(_archived())
        crawlers = {DMM: MockCrawler(no_plot), DB: MockCrawler(_film()), BUS: MockCrawler(_film()), WB: rescue}
        result = await _run(crawlers)
        assert len(rescue.fetch_calls) == 1
        assert list(result.metadata.extrafanart_urls) == [DMM, WB]
        assert result.metadata.extrafanart_urls[DMM] == ["http://dmm/e1.jpg"]
        assert result.metadata.extrafanart_urls[WB] == ["http://wb/e1.jpg", "http://wb/e2.jpg"]
        assert result.metadata.plot == "存档里的あらすじ"  # 简介照常补上
        assert result.metadata.poster_urls == ["http://dmm/p.jpg"]  # 封面已有, 不追加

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
        assert record["reason"] == "rescue_conflict"
        assert record["needs_review"] is False
        assert not result.identity_disputes
        # 前两段的结果不受影响.
        assert meta.title == TITLE and meta.field_sources["title"] == DB

    @pytest.mark.asyncio
    async def test_unsure_result_is_discarded(self) -> None:
        sparse = MediaMetadata(number=NUMBER, release="2018-08-19", plot="只有日期可比")
        result = await _run(_gone_dmm_crawlers(MockCrawler(sparse)))
        assert result.metadata.plot is None
        assert result.excluded_sources[0]["reason"] == "rescue_unsure"

    @staticmethod
    async def _run_no_reference(first: MediaMetadata | None, second: MediaMetadata | None, **kw):
        witness = FileWitness(view=None, file_duration=kw.pop("file_duration", None))
        """前两段全落空 (DMM 下架、各站没收); 两个兜底站 (存档 DMM 与存档官网, 不同站点组) 各给一份结果."""
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            WB: MockCrawler(first),
            WBO: MockCrawler(second),
        }
        return await aggregate(
            SearchQuery(NUMBER, **kw),
            crawlers,
            _priority([DMM, DB, BUS, WB, WBO]),
            rescue_sites=frozenset({WB, WBO}),
            witness=witness,
        )

    @pytest.mark.asyncio
    async def test_no_reference_two_independent_rescue_sites_agree(self) -> None:
        # 前两段没有任何数据: 兜底照常请求, 两个独立站点组给出同一部 (日期 / 时长 / 演员 / 标题一致) 就采用.
        result = await self._run_no_reference(_archived(), _film(plot="官网の紹介", series="官网シリーズ"))
        assert result.metadata.plot == "存档里的あらすじ"
        assert result.metadata.series == "存档シリーズ"
        assert not result.identity_disputes and not result.excluded_sources
        assert {r["site"]: r["status"] for r in result.rescue_report} == {WB: "accepted", WBO: "accepted"}

    @pytest.mark.asyncio
    async def test_no_reference_single_site_goes_to_identity_review(self) -> None:
        # 只有一个兜底站给出结果: 证据不够, 不写入任何影片字段, 转身份待审并留下快照.
        result = await self._run_no_reference(_archived(), None)
        assert result.metadata.plot is None and result.metadata.series is None
        assert not result.metadata.thumb_urls
        assert [d["site"] for d in result.identity_disputes] == [WB]
        assert result.identity_disputes[0]["dimensions"] == ["rescue_unverified"]
        assert result.identity_disputes[0]["needs_review"] is True
        assert WB in result.raw and result.raw[WB]["_identity"]["state"] == "disputed"
        assert [(r["site"], r["status"], r["reason"]) for r in result.rescue_report if r["site"] == WB] == [
            (WB, "discarded", "rescue_unverified")
        ]

    @pytest.mark.asyncio
    async def test_no_reference_conflicting_sites_are_both_held(self) -> None:
        other = _film(release="2013-02-01", runtime=90, actors=["別人"], plot="另一部")
        result = await self._run_no_reference(_archived(), other)
        assert result.metadata.plot is None
        assert {d["site"] for d in result.identity_disputes} == {WB, WBO}

    @pytest.mark.asyncio
    async def test_no_reference_file_duration_plus_one_corroboration(self) -> None:
        # 只有一个兜底站: 片长与文件时长吻合, 但没有任何正面印证 -> 仍转待审.
        fd = FileDuration(seconds=148 * 60, tolerance_percent=5, tolerance_minutes=3)
        result = await self._run_no_reference(_archived(), None, file_duration=fd)
        assert result.metadata.plot is None and [d["site"] for d in result.identity_disputes] == [WB]

    def test_judge_without_reference_duration_basis(self) -> None:
        fd = FileDuration(seconds=148 * 60, tolerance_percent=5, tolerance_minutes=3)
        # 片长吻合文件 + 与另一个独立站点组有一项非片长维度一致 (这里只有日期一致, 不够 peers 的两项) -> duration 采信.
        a = _film(actors=[], title=None)
        b = _film(runtime=None, actors=[], title=None)
        verdicts = judge_without_reference([(WB, WB, a), (WBO, WBO, b)], NUMBER, fd)
        assert verdicts[WB].accepted and verdicts[WB].basis == "duration"
        assert not verdicts[WBO].accepted

    def test_judge_without_reference_exact_cid_is_a_strong_reference(self) -> None:
        strong = _film(source_url="https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst00123/", runtime=None, actors=[])
        weak = _film(runtime=None, actors=[], title=None)
        verdicts = judge_without_reference([(WB, WB, strong), (WBO, WBO, weak)], NUMBER)
        assert verdicts[WB].accepted and verdicts[WBO].accepted  # 一项日期一致就够凑数
        assert has_exact_archive_cid(WB, strong, NUMBER) and not has_exact_archive_cid(WB, strong, "TST-124")
        # 没有强参照时同样的数据凑不够两项.
        plain = _film(runtime=None, actors=[], title=None)
        assert not judge_without_reference([(WB, WB, plain), (WBO, WBO, weak)], NUMBER)[WB].accepted

    @pytest.mark.asyncio
    async def test_dmm_cdn_images_rebuilt_after_identity_confirmed(self) -> None:
        # DMM 详情页 404、存档页没带封面: 通过核对的存档来源按 cid 拼图床地址并探测, 作海报 / 封面候选.
        class Archive(MockCrawler):
            async def probe_cdn_images(self, meta: MediaMetadata):
                return ["http://pics/pl.jpg"], ["http://pics/ps.jpg"]

        page = _archived().model_copy(
            update={
                "poster_urls": [],
                "thumb_urls": [],
                "source_url": "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst00123/",
            }
        )
        # 参照存在 (DB 有数据) 时身份由核对确定, 才拼图.
        crawlers = {DMM: MockCrawler(None), DB: MockCrawler(_film()), BUS: MockCrawler(None), WB: Archive(page)}
        result = await _run(crawlers)
        assert result.metadata.thumb_urls == ["http://pics/pl.jpg"]
        assert result.metadata.poster_urls == ["http://pics/ps.jpg"]
        assert result.metadata.item_sources["thumb_urls"] == {"http://pics/pl.jpg": WB}

    @pytest.mark.asyncio
    async def test_cdn_probe_only_when_requested_and_result_saved_in_snapshot(self) -> None:
        # 真请求时探测一次、结果与时间记进该站快照; 只读快照 (没点名) 不发 HEAD, 只用快照里已有的结果; 没有就没有.
        calls: list[str] = []

        class Archive(MockCrawler):
            async def probe_cdn_images(self, meta: MediaMetadata):
                calls.append("probe")
                return ["http://pics/pl.jpg"], ["http://pics/ps.jpg"]

        page = _archived().model_copy(
            update={
                "poster_urls": [],
                "thumb_urls": [],
                "source_url": "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst00123/",
            }
        )

        def crawlers() -> dict:
            return {
                DMM: MockCrawler(None),
                DB: MockCrawler(_film()),
                BUS: MockCrawler(None),
                WB: Archive(page.model_copy(deep=True)),
            }

        first = await _run(crawlers())
        assert calls == ["probe"]
        saved = first.raw[WB]["cdn_probe"]
        assert saved["thumbs"] == ["http://pics/pl.jpg"] and saved["probed_at"]
        # 只读快照: 库里的快照没有探测结果 -> 不探测, 封面留空.
        calls.clear()
        with engine.cache_only_sites([WB]):
            plain = await _run(crawlers(), cache={WB: page.model_dump()})
        assert calls == [] and plain.metadata.thumb_urls == []
        # 只读快照带着探测结果 -> 直接用, 仍不探测.
        with engine.cache_only_sites([WB]):
            again = await _run(crawlers(), cache={WB: first.raw[WB]})
        assert calls == [] and again.metadata.thumb_urls == ["http://pics/pl.jpg"]
        # 真请求但缓存里已有未过期的探测结果: 复用.
        await _run(crawlers(), cache={WB: first.raw[WB]})
        assert calls == []

    @pytest.mark.asyncio
    async def test_exclusion_mark_records_reason_and_legacy_unsure_is_rejudged_from_cache(self) -> None:
        # 一致维度不足被丢的兜底结果: 标记里必须有理由 (旧标记没有 reason、没有冲突维度, 是 119 个空标记的来源).
        sparse = MediaMetadata(number=NUMBER, release="2018-08-19", plot="只有日期可比")
        result = await _run(_gone_dmm_crawlers(MockCrawler(sparse)))
        mark = result.identity_raw[WB]["_identity"]
        assert mark["state"] == "excluded" and mark["reason"] == "rescue_unsure" and mark["agree"] == ["date"]
        assert mark["main_sites"] == [DB, BUS]
        # 旧标记 (没有 reason / 冲突 / 维度) 的快照: 只读快照重新合并时重新判; 这次库里的数据够了 (旧页补全了片长与演员) -> 采用.
        legacy = {
            **_archived().model_dump(),
            "_identity": {
                "state": "excluded",
                "at": "x",
                "site": WB,
                "conflicts_with": [],
                "dimensions": [],
                "main_sites": [DB],
            },
        }
        assert is_rescue_rejudgeable(legacy)
        with engine.cache_only_sites([WB]):
            rejudged = await _run(_gone_dmm_crawlers(MockCrawler(None)), cache={WB: legacy})
        assert rejudged.metadata.plot == "存档里的あらすじ"
        assert "_identity" not in rejudged.raw[WB]
        # 有冲突的排除不会被重判.
        conflicting = {**legacy, "_identity": {**legacy["_identity"], "conflicts_with": [DB], "dimensions": ["date"]}}
        assert not is_rescue_rejudgeable(conflicting)

    @pytest.mark.parametrize(
        ("mark", "stale", "rejudge", "adopted"),
        [
            # 离线重算: 因冲突被丢的兜底结果按现行规则重判 (当时的冲突来自参照里后来清掉的占位名).
            ({"reason": "rescue_conflict", "conflicts_with": [DB], "dimensions": ["actors"]}, None, True, True),
            # (fork) 但兜底站结果没核实 (rescue_unsure / rescue_no_reference) 的排除离线不放行: 放行后会被选成标题 / 发行日的来源 (NHDTB-432 的 hmv).
            ({"reason": "rescue_unsure", "conflicts_with": [], "dimensions": []}, None, True, False),
            ({"reason": "rescue_no_reference", "conflicts_with": [], "dimensions": []}, None, True, False),
            # 但结论掺了旧 NFO 证人 (冲突对象里有 file_witness) 的兜底标记要重判: 旧 NFO 不参与身份判断.
            ({"conflicts_with": [DB, "file_witness"], "dimensions": ["actors"]}, None, True, True),
            # 用户手改锁判出的排除不动.
            ({"basis": "user_witness", "conflicts_with": ["file_witness"], "dimensions": ["date"]}, None, True, False),
            # 不是离线重算 (只读快照重新合并) 照旧不重判.
            ({"reason": "rescue_conflict", "conflicts_with": [DB], "dimensions": ["actors"]}, None, False, False),
            # (fork) 旧 NFO 窄化打的排除依据里掺了旧 NFO, 重判.
            ({"reason": "nfo_narrowed", "conflicts_with": [], "dimensions": []}, None, True, True),
            # 去掉标记后 _stale 不让用 (线索对不上) 的也不动.
            (
                {"reason": "rescue_conflict", "conflicts_with": [DB], "dimensions": ["date"]},
                "clue_mismatch",
                True,
                False,
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_offline_rejudges_rescue_results_excluded_for_a_conflict(
        self, mark: dict[str, object], stale: str | None, rejudge: bool, adopted: bool
    ) -> None:
        snapshot: dict[str, object] = {
            **_archived().model_dump(),
            "_identity": {"state": "excluded", "at": "x", "site": WB, "main_sites": [DB, BUS], **mark},
        }
        if stale is not None:
            snapshot["_stale"] = {"at": "x", "reason": stale}
        with engine.cache_only_sites([WB]), engine.rejudge_identity_marks(rejudge):
            result = await _run(_gone_dmm_crawlers(MockCrawler(None)), cache={WB: snapshot})
        assert (result.metadata.plot == "存档里的あらすじ") is adopted
        if adopted:
            assert "_identity" not in result.raw[WB]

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
    async def test_rescue_failure_leaves_first_two_phases_intact(self) -> None:
        crawlers = _gone_dmm_crawlers(FailingCrawler())
        result = await _run(crawlers)
        assert result.metadata.title == TITLE
        assert result.metadata.thumb_urls == ["http://db/t.jpg", "http://bus/t.jpg"]
        assert WB in result.failed_sites and WB in result.sites_queried
        assert WB not in result.raw
        assert not result.excluded_sources

    @pytest.mark.asyncio
    async def test_rescue_returning_nothing_is_just_a_failed_site(self) -> None:
        result = await _run(_gone_dmm_crawlers(MockCrawler(None)))
        assert WB in result.failed_sites
        assert result.metadata.field_sources["title"] == DB

    @pytest.mark.asyncio
    async def test_cached_snapshot_is_reused_without_a_request(self) -> None:
        rescue = MockCrawler(_archived())
        cache = {WB: _archived().model_dump()}
        result = await _run(_gone_dmm_crawlers(rescue), cache=cache)
        assert rescue.fetch_calls == []
        assert result.metadata.plot == "存档里的あらすじ"
        assert result.metadata.field_sources["plot"] == WB

    @pytest.mark.asyncio
    async def test_rescue_is_not_on_any_field_chain_and_never_excludes_others(self) -> None:
        # 兜底站判为不同片时, 前两段的站一个也不会被排除 (不参与权威锚).
        other = _archived().model_copy(update={"release": "2013-02-01", "runtime": 90, "actors": []})
        result = await _run(_gone_dmm_crawlers(MockCrawler(other)))
        assert {item["site"] for item in result.excluded_sources} == {WB}
        assert set(result.raw) == {DB, BUS}

    @pytest.mark.asyncio
    async def test_unrouted_rescue_is_skipped_silently(self) -> None:
        class Picky(MockCrawler):
            def accepts(self, query) -> bool:
                return False

        rescue = Picky(_archived())
        result = await _run(_gone_dmm_crawlers(rescue))
        assert rescue.fetch_calls == []
        assert WB not in result.sites_queried and WB not in result.failed_sites

    @pytest.mark.asyncio
    async def test_without_rescue_sites_the_route_is_unchanged(self) -> None:
        # 不声明兜底站时, 同一个站按普通来源进字段链 (向后兼容: 老调用方的行为不变).
        crawlers = _gone_dmm_crawlers(MockCrawler(_archived()))
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS, WB]))
        assert WB in result.raw
        assert result.metadata.field_sources["plot"] == WB

    @pytest.mark.asyncio
    async def test_every_rescue_is_requested_even_when_the_first_fills_everything(self) -> None:
        # 不再「找到第一个就停」: 允许字段里有空的站全部请求, 取值交叉验证后才采用 (见 test_rescue_cross_verify).
        first, second = MockCrawler(_archived()), MockCrawler(_archived())
        crawlers = {**_gone_dmm_crawlers(first), WBO: second}
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB, BUS, WB, WBO]),
            rescue_sites=frozenset({WB, WBO}),
        )
        assert len(first.fetch_calls) == 1 and len(second.fetch_calls) == 1
        assert result.metadata.field_sources["plot"] == WB  # 一致时记第一个
        assert result.rescue_fields["plot"] == [WB, WBO]

    @pytest.mark.asyncio
    async def test_second_rescue_runs_when_the_first_leaves_gaps(self) -> None:
        first = MockCrawler(_film(plot=None, thumb_urls=["http://wb/t.jpg"]))
        second = MockCrawler(_archived())
        crawlers = {**_gone_dmm_crawlers(first), WBO: second}
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB, BUS, WB, WBO]),
            rescue_sites=frozenset({WB, WBO}),
        )
        assert len(first.fetch_calls) == 1 and len(second.fetch_calls) == 1
        assert result.metadata.field_sources["plot"] == WBO

    @pytest.mark.asyncio
    async def test_field_blacklist_applies_to_rescue_sources(self) -> None:
        # 用户在字段黑名单里把兜底站从简介 / 剧照 / 封面上去掉: 第三段也不能用它补这几项, 其余字段照补.
        priority = _priority([DMM, DB, BUS, WB])
        for field in (MetadataField.PLOT, MetadataField.EXTRAFANART, MetadataField.POSTER_URLS):
            priority[field] = [DMM, DB, BUS]
        allowed = frozenset(ALL_FIELDS) - {MetadataField.PLOT, MetadataField.EXTRAFANART, MetadataField.POSTER_URLS}
        result = await aggregate(
            SearchQuery(NUMBER),
            _gone_dmm_crawlers(MockCrawler(_archived())),
            priority,
            rescue_sites=frozenset({WB}),
            rescue_fields={WB: allowed},
        )
        meta = result.metadata
        assert meta.plot is None and "plot" not in meta.field_sources
        assert meta.extrafanart_urls == {}
        assert meta.poster_urls == []
        assert meta.series == "存档シリーズ" and meta.field_sources["series"] == WB

    @pytest.mark.asyncio
    async def test_rescue_site_blacklisted_on_every_field_is_not_requested(self) -> None:
        rescue = MockCrawler(_archived())
        result = await aggregate(
            SearchQuery(NUMBER),
            _gone_dmm_crawlers(rescue),
            _priority([DMM, DB, BUS]),
            rescue_sites=frozenset({WB}),
            rescue_fields={WB: frozenset()},
        )
        assert rescue.fetch_calls == []
        assert WB not in result.sites_queried

    @pytest.mark.asyncio
    async def test_unexpected_error_in_the_third_phase_is_contained(self) -> None:
        # 第三段自身的意外 (不是来源请求失败) 只记日志: 前两段的取值、raw 与 failed 原样.
        class Broken(MockCrawler):
            def accepts(self, query) -> bool:
                raise RuntimeError("boom")

        rescue = Broken(_archived())
        result = await _run(_gone_dmm_crawlers(rescue))
        assert rescue.fetch_calls == []
        assert result.metadata.title == TITLE and result.metadata.field_sources["title"] == DB
        assert result.metadata.plot is None
        assert set(result.raw) == {DB, BUS}
        assert result.failed_sites == [DMM]
        assert WB not in result.sites_queried


AVB = "avbase"


def _avbase(*actors: tuple[str, ActorGender], **kw: object) -> MediaMetadata:
    """avbase 的演员兜底: 同一部片的日期 / 时长 / 标题 + 演员 (男优 note=男優 标 MALE, 其余 UNKNOWN); 其它字段也带上, 用来证明它们不会被补."""
    return _film(
        actors=[FilmActor(name=name, gender=gender) for name, gender in actors],
        plot="avbase 的简介",
        series="avbase シリーズ",
        thumb_urls=["http://avb/t.jpg"],
        **kw,
    )


def _only_actors() -> dict[str, frozenset[MetadataField]]:
    return {AVB: frozenset({MetadataField.ACTORS})}


def _full_but_actors(*, actors: list[FilmActor]) -> MediaMetadata:
    """除演员外关键字段都齐的 DMM 结果."""
    return _full_dmm().model_copy(update={"actors": actors})


async def _run_avbase(crawlers: dict, **kw: object):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB]),
        rescue_sites=[AVB],
        rescue_fields=_only_actors(),
        **kw,  # type: ignore[arg-type]
    )


MALE = FilmActor(name="男優甲", gender=ActorGender.MALE)
FEMALE = FilmActor(name=ACTRESS, gender=ActorGender.FEMALE)


class TestPerFieldAndActors:
    @pytest.mark.asyncio
    async def test_avbase_only_fills_actors_even_when_other_fields_are_empty(self) -> None:
        # 演员为空 (DMM 没给): avbase 整份补上, 它的简介 / 系列 / 缩略图一概不要.
        rescue = MockCrawler(_avbase((ACTRESS, ActorGender.UNKNOWN), ("男優甲", ActorGender.MALE)))
        crawlers = {DMM: MockCrawler(_full_but_actors(actors=[])), DB: MockCrawler(_film(actors=[])), AVB: rescue}
        crawlers[DMM] = MockCrawler(_full_but_actors(actors=[]))
        result = await _run_avbase(crawlers)
        meta = result.metadata
        assert len(rescue.fetch_calls) == 1
        # 男优不补, 非男优整份采用, 来源标 rescue 键.
        assert [a.name for a in meta.actors] == [ACTRESS]
        assert meta.field_sources["actors"] == AVB
        assert meta.plot == "あらすじ" and meta.field_sources["plot"] == DMM
        assert meta.series is None and "series" not in meta.field_sources
        assert meta.thumb_urls == ["http://dmm/t.jpg"]
        assert result.rescue_sources == [AVB] and result.rescue_accepted == [AVB]

    @pytest.mark.asyncio
    async def test_other_empty_fields_alone_do_not_make_avbase_run(self) -> None:
        # 演员齐、只缺系列: avbase 允许字段 (演员) 没有空, 不请求; 触发条件 (剧照空) 与它无关.
        no_fanart = _full_dmm().model_copy(update={"extrafanart": []})
        rescue = MockCrawler(_avbase((ACTRESS, ActorGender.UNKNOWN)))
        result = await _run_avbase({DMM: MockCrawler(no_fanart), DB: MockCrawler(_film()), AVB: rescue})
        assert rescue.fetch_calls == []
        assert AVB not in result.sites_queried and AVB not in result.failed_sites
        assert result.rescue_sources == []

    @pytest.mark.asyncio
    async def test_male_only_list_triggers_and_gets_non_male_appended(self) -> None:
        # javdb 企划 / 素人片常常只列男优: 名单里没有非男优就算空, 触发并在原名单后接上非男优; 男优不补.
        crawlers = {
            DMM: MockCrawler(_full_but_actors(actors=[MALE])),
            DB: MockCrawler(_film(actors=[MALE])),
            AVB: MockCrawler(
                _avbase(
                    ("男優甲", ActorGender.MALE),
                    (ACTRESS, ActorGender.UNKNOWN),
                    ("男優乙", ActorGender.MALE),
                    ("新人", ActorGender.UNKNOWN),
                )
            ),
        }
        result = await _run_avbase(crawlers)
        meta = result.metadata
        assert [a.name for a in meta.actors] == [ACTRESS, "新人"]  # 男演员一律不进名单 (用户 12-16 定)
        # 名单头仍是原来源; 补入的人记进「演员由多个来源合并补入」.
        assert meta.field_sources["actors"] == AVB  # dmm 只列男优 = 没有演员, 名单取自 avbase
        assert result.rescue_accepted == [AVB]
        assert result.rescue_accepted == [AVB]

    @pytest.mark.asyncio
    async def test_appended_actors_are_deduplicated_by_gender_key(self) -> None:
        # avbase 把同一个男优标成未知 (note 缺失): 名字与原名单重复, 不重复补入.
        crawlers = {
            DMM: MockCrawler(_full_but_actors(actors=[MALE])),
            DB: MockCrawler(_film(actors=[MALE])),
            AVB: MockCrawler(_avbase(("男優　甲", ActorGender.UNKNOWN), (ACTRESS, ActorGender.UNKNOWN))),
        }
        result = await _run_avbase(crawlers)
        # dmm 标男的人从 dmm 去掉; avbase 没标性别的同一个人 (写法差一个空格) 保留 (只有一个来源标男, 不够去掉)
        assert [a.name for a in result.metadata.actors] == ["男優甲", ACTRESS]

    @pytest.mark.asyncio
    async def test_non_male_actor_present_means_avbase_is_not_requested(self) -> None:
        rescue = MockCrawler(_avbase(("新人", ActorGender.UNKNOWN)))
        no_plot = _full_dmm().model_copy(update={"plot": None})  # 触发条件成立, 但演员不缺
        result = await _run_avbase({DMM: MockCrawler(no_plot), DB: MockCrawler(_film()), AVB: rescue})
        assert rescue.fetch_calls == []
        assert [a.name for a in result.metadata.actors] == [ACTRESS]

    @pytest.mark.asyncio
    async def test_genders_are_borrowed_before_judging_emptiness(self) -> None:
        # DMM TV 一类来源演员全是未知, 靠别站借到「男」; 借完只剩男优才算空 (反过来, 借到「女」就不空).
        unknown_male = FilmActor(name="男優甲", gender=ActorGender.UNKNOWN)
        crawlers = {
            DMM: MockCrawler(_full_but_actors(actors=[unknown_male])),
            DB: MockCrawler(_film(actors=[MALE])),
            AVB: MockCrawler(_avbase(("男優甲", ActorGender.MALE), (ACTRESS, ActorGender.UNKNOWN))),
        }
        result = await _run_avbase(crawlers)
        assert [a.name for a in result.metadata.actors] == ["男優甲", ACTRESS]
        crawlers[AVB] = rescue_not_called = MockCrawler(
            _avbase(("男優甲", ActorGender.MALE), (ACTRESS, ActorGender.UNKNOWN))
        )
        crawlers[DB] = MockCrawler(_film(actors=[FEMALE.model_copy(update={"name": "男優甲"})]))
        again = await _run_avbase(crawlers)
        assert rescue_not_called.fetch_calls == []
        assert [a.gender for a in again.metadata.actors] == [ActorGender.FEMALE]


class TestRescueRules:
    @pytest.mark.asyncio
    async def test_not_found_is_not_a_failed_site(self) -> None:
        class Missing:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.NOT_FOUND, detail="没有存档快照")

        result = await _run(_gone_dmm_crawlers(Missing()))
        # 请求过了 (记进 sites_queried / rescue_sources), 但「查无此片」不进 failed.
        assert WB in result.sites_queried and result.rescue_sources == [WB]
        assert WB not in result.failed_sites
        assert result.rescue_accepted == []
        assert result.metadata.field_sources["title"] == DB

    @pytest.mark.asyncio
    async def test_real_errors_are_failed_sites(self) -> None:
        class Down:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.NETWORK, detail="连不上")

        result = await _run(_gone_dmm_crawlers(Down()))
        assert WB in result.failed_sites and result.rescue_sources == [WB]

    @pytest.mark.asyncio
    async def test_progress_is_reported_once_per_requested_site(self) -> None:
        messages: list[str] = []

        async def on_progress(current: int, total: int, message: str = "") -> None:
            messages.append(message)

        first = MockCrawler(_film(plot=None, thumb_urls=["http://wb/t.jpg"]))
        second = MockCrawler(_archived())
        crawlers = {**_gone_dmm_crawlers(first), WBO: second}
        await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB, BUS]),
            on_progress=on_progress,
            rescue_sites=[WB, WBO],
        )
        assert messages.count("rescue") == 2
        # 第三段的进度排在前两段之后.
        assert messages[-2:] == ["rescue", "rescue"]

    @pytest.mark.asyncio
    async def test_rescue_sites_are_requested_in_the_given_order(self) -> None:
        order: list[str] = []

        class Tracking(MockCrawler):
            def __init__(self, name: str, result: MediaMetadata) -> None:
                super().__init__(result)
                self._name = name

            async def fetch(self, query, options=None):
                order.append(self._name)
                return await super().fetch(query, options)

        crawlers = {
            **_gone_dmm_crawlers(Tracking(WB, _film(plot=None))),
            WBO: Tracking(WBO, _film(plot=None)),
            AVB: Tracking(AVB, _film(plot=None)),
        }
        await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[AVB, WBO, WB])
        assert order == [AVB, WBO, WB]

    @pytest.mark.asyncio
    async def test_total_timeout_keeps_what_was_filled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.3)

        class Slow:
            async def fetch(self, query, options=None):
                await asyncio.sleep(30)

        first = MockCrawler(_film(plot="先到的简介", thumb_urls=["http://wb/t.jpg"]))
        crawlers = {**_gone_dmm_crawlers(first), WBO: Slow()}
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[WB, WBO])
        # 第一站补的保留; 超时的第二站没有结果, 前两段不受影响.
        assert result.metadata.plot == "先到的简介" and result.metadata.field_sources["plot"] == WB
        assert result.metadata.title == TITLE
        assert WBO not in result.raw

    @pytest.mark.asyncio
    async def test_doubtful_authoritative_site_joins_the_references(self) -> None:
        # dmm 与 r18dev 互相对不上 (权威站冲突): 没有主群, 已定值取自 dmm. 兜底结果与已定值 (dmm) 一致,
        # 却与存疑的 r18dev 冲突 -> 丢弃 (单看已定值参照会放行).
        other = _film(release="2013-02-01", runtime=90, actors=["別人"], title="別の片")
        crawlers = {
            DMM: MockCrawler(_film()),
            "r18dev": MockCrawler(other),
            WB: MockCrawler(_archived()),
        }
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, "r18dev", WB]),
            rescue_sites=[WB],
        )
        assert [item["site"] for item in result.identity_disputes] == ["r18dev"]
        assert result.metadata.plot is None
        record = next(item for item in result.excluded_sources if item["site"] == WB)
        assert record["reason"] == "rescue_conflict" and "r18dev" in record["conflicts_with"]
        assert result.rescue_accepted == []

    @pytest.mark.asyncio
    async def test_results_discarded_by_identity_never_reach_accepted(self) -> None:
        other = _archived(actors=["別人"]).model_copy(update={"release": "2013-02-01", "runtime": 90})
        result = await _run(_gone_dmm_crawlers(MockCrawler(other)))
        assert result.rescue_sources == [WB] and result.rescue_accepted == []

    @pytest.mark.asyncio
    async def test_field_priority_entries_for_rescue_sites_are_ignored(self) -> None:
        # field_priority 里把兜底站排到字段链最前: 不进字段链 (前两段的取值不变), 它仍只在第三段补空.
        priority = _priority([DMM, DB, BUS, WB])
        priority[MetadataField.TITLE] = [WB, DB, BUS]
        result = await _run_with(priority, _gone_dmm_crawlers(MockCrawler(_archived())))
        assert result.metadata.field_sources["title"] == DB
        assert result.metadata.field_sources["plot"] == WB


async def _run_with(priority, crawlers):
    return await aggregate(SearchQuery(NUMBER), crawlers, priority, rescue_sites=frozenset({WB}))


class TestEmptyFields:
    def test_empty_definition(self) -> None:
        empty = AggregatedMetadata(number=NUMBER)
        assert empty_fields(empty) >= {
            MetadataField.PLOT,
            MetadataField.POSTER_URLS,
            MetadataField.THUMB_URLS,
            MetadataField.EXTRAFANART,
            MetadataField.ACTORS,
            MetadataField.SERIES,
            MetadataField.TITLE,
        }
        filled = AggregatedMetadata(
            number=NUMBER,
            title=TITLE,
            actors=[FEMALE],
            plot="x",
            field_sources={"title": DB, "plot": DB},
        )
        out = empty_fields(filled)
        assert MetadataField.ACTORS not in out and MetadataField.PLOT not in out and MetadataField.TITLE not in out
        # 只有男优的名单仍算空.
        assert MetadataField.ACTORS in empty_fields(AggregatedMetadata(number=NUMBER, actors=[MALE]))


ENGLISH_PLOT = "An English description from a multi-language site."


@pytest.mark.parametrize(
    ("desc", "main_plot", "rescue_plot", "expected_plot", "expected_source", "expected_note"),
    [
        ("链上只有英文: 兜底站的日文原文胜出", ENGLISH_PLOT, "存档里的あらすじ", "存档里的あらすじ", WB, None),
        (
            "兜底站也只有英文: 取链上的英文并记备注",
            ENGLISH_PLOT,
            "English from the archive.",
            ENGLISH_PLOT,
            DB,
            f"foreign_language_only:{DB}",
        ),
        (
            "链上没有简介、兜底站只有英文: 取兜底站的英文并记备注",
            None,
            "English from the archive.",
            "English from the archive.",
            WB,
            f"foreign_language_only:{WB}",
        ),
    ],
)
@pytest.mark.asyncio
async def test_english_only_plot_waits_for_rescue(
    desc: str,
    main_plot: str | None,
    rescue_plot: str,
    expected_plot: str,
    expected_source: str,
    expected_note: str | None,
) -> None:
    crawlers = {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(plot=main_plot, thumb_urls=["http://db/t.jpg"])),
        BUS: MockCrawler(_film(thumb_urls=["http://bus/t.jpg"])),
        WB: MockCrawler(_film(plot=rescue_plot, source_url="https://www.dmm.co.jp/x")),
    }
    result = await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS, WB]),
        rescue_sites=frozenset({WB}),
        field_language={MetadataField.PLOT: Language.ZH_CN},
    )
    meta = result.metadata
    assert meta.plot == expected_plot, desc
    assert meta.field_sources["plot"] == expected_source, desc
    assert result.field_notes.get("plot", []) == ([expected_note] if expected_note else []), desc


@pytest.mark.parametrize(("title_hours", "accepted"), [("全4時間", True), ("全2時間", False), ("", False)])
def test_runtime_copied_from_the_title_is_no_conflict(title_hours: str, accepted: bool) -> None:
    """(fork, Q325) 站点把片名里的总时数填成片长: 标题与日期都对得上时不按片长冲突丢弃."""
    title = f"憧れのスチュワーデスと性交 10周年特別版{title_hours} 秋吉ひな"
    refs = build_views([(DB, _film(title=title, runtime=112)), (BUS, _film(title=title, runtime=112))])
    verdict = judge_rescue(WB, _archived(title=title, runtime=240), refs)
    assert verdict.accepted is accepted
