"""第三段「全查、互证、再采用」: 多个兜底站全部请求, 演员 / 标量按来源数交叉验证, 后请求的站拿前面通过的结果当参照;
以及身份核对的演员维度只看非男优 (参照里只有男优时这一维不参与)."""

from __future__ import annotations

import asyncio

import pytest

from amane.aggregate import aggregate, engine
from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.identity import Dimension, build_views
from amane.aggregate.rescue import (
    RescueReason,
    ScalarStatus,
    choose_scalar,
    consensus_actors,
    judge_rescue,
)
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, MetadataField
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import (
    ACTRESS,
    AVB,
    BUS,
    DB,
    DMM,
    MALE,
    NUMBER,
    WB,
    WBO,
    _film,
    _priority,
)

MALE_A = FilmActor(name="男優甲", gender=ActorGender.MALE)


def _unknown(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.UNKNOWN) for n in names]


def _male_only_main() -> dict:
    """前两段: DMM 搜不到, javdb / javbus 有日期 / 时长 / 标题但名单里只有男优 (企划 / 素人片的常态)."""
    return {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(actors=[MALE])),
        BUS: MockCrawler(_film(actors=[MALE])),
    }


async def _run(crawlers: dict, rescue: list[str], **kw: object):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS]),
        rescue_sites=rescue,
        **kw,  # type: ignore[arg-type]
    )


def _rescue(**kw: object) -> MediaMetadata:
    """兜底站的结果: 同一部片的日期 / 时长 / 标题, 其它字段按需覆盖."""
    return _film(**kw)


class TestIdentityActorDimension:
    """身份核对的演员维度: 兜底来源是来补缺非男优的."""

    def test_male_only_reference_does_not_decide_the_actor_dimension(self) -> None:
        refs = build_views([(DB, _film(actors=[MALE_A]))])
        verdict = judge_rescue(WB, _rescue(actors=_unknown("女優乙", "女優丙")), refs)
        assert verdict.accepted
        # 演员维度既不是一致也不是冲突: 通过靠的是日期 / 时长 / 标题.
        assert Dimension.ACTORS not in verdict.agree and Dimension.ACTORS not in verdict.conflict
        assert len(verdict.agree) >= 2

    def test_reference_without_actors_does_not_decide_it_either(self) -> None:
        refs = build_views([(DB, _film(actors=[]))])
        assert judge_rescue(WB, _rescue(actors=_unknown("女優乙")), refs).accepted

    def test_male_only_reference_alone_is_not_a_third_agreeing_dimension(self) -> None:
        # 参照只有男优、兜底结果的名单里恰好也有他: 不算「演员一致」, 只剩日期这一维 -> 比不出.
        refs = build_views([(DB, MediaMetadata(number=NUMBER, release="2018-08-19", actors=[MALE_A]))])
        meta = MediaMetadata(number=NUMBER, release="2018-08-19", actors=_unknown("男優甲"))
        verdict = judge_rescue(WB, meta, refs, known_male={"男優甲"})
        assert not verdict.accepted and verdict.reason is RescueReason.UNSURE

    def test_both_sides_have_non_male_lists_that_do_not_intersect_conflicts(self) -> None:
        # 只有演员不相交、其余维度都一致 (日期 / 片长 / 标题至少两项): 不排除, 软冲突记下, 共演由共演判定处置
        refs = build_views([(DB, _film(actors=[FilmActor(name="女優甲", gender=ActorGender.FEMALE), MALE_A]))])
        verdict = judge_rescue(WB, _rescue(actors=_unknown("女優乙")), refs)
        assert verdict.accepted and verdict.soft_conflict == (Dimension.ACTORS,)
        # 其余维度只有一项一致时, 演员不相交照旧是冲突
        thin = build_views([(DB, MediaMetadata(number=NUMBER, release="2018-08-19", actors=_unknown("女優甲")))])
        weak = judge_rescue(WB, MediaMetadata(number=NUMBER, release="2018-08-19", actors=_unknown("女優乙")), thin)
        assert not weak.accepted and Dimension.ACTORS in weak.conflict

    def test_partial_reference_list_is_not_a_conflict_even_with_few_agreeing_dimensions(self) -> None:
        # 参照只列了一个人 (部分名单), 兜底来源列了四个: 名单不完整, 不相交不算冲突
        thin = build_views([(DB, MediaMetadata(number=NUMBER, release="2018-08-19", actors=_unknown("女優甲")))])
        meta = MediaMetadata(number=NUMBER, release="2018-08-19", actors=_unknown("女優乙", "女優丙", "女優丁"))
        verdict = judge_rescue(WB, meta, thin)
        assert Dimension.ACTORS not in verdict.conflict

    def test_overlapping_non_male_lists_agree(self) -> None:
        refs = build_views([(DB, _film(actors=[FilmActor(name=ACTRESS, gender=ActorGender.FEMALE)]))])
        verdict = judge_rescue(WB, _rescue(actors=_unknown(ACTRESS, "女優乙")), refs)
        assert verdict.accepted and Dimension.ACTORS in verdict.agree

    def test_known_male_from_another_source_counts(self) -> None:
        # 参照站没标性别 (DMM TV 一类全是未知), 但别的来源标过他是男优: 他不参与演员维度.
        refs = build_views([(DB, _film(actors=_unknown("男優甲")))])
        assert judge_rescue(WB, _rescue(actors=_unknown("女優乙")), refs).soft_conflict == (Dimension.ACTORS,)
        known = judge_rescue(WB, _rescue(actors=_unknown("女優乙")), refs, known_male={"男優甲"})
        assert known.accepted and known.soft_conflict == ()

    @pytest.mark.asyncio
    async def test_engine_fills_the_non_male_when_the_reference_only_has_a_male(self) -> None:
        # 兜底来源 (如 avbase) 名单里没有这位男优, 其它两维一致: 通过并补入女优.
        rescue = MockCrawler(_rescue(actors=_unknown("女優乙", "女優丙")))
        result = await _run({**_male_only_main(), AVB: rescue}, [AVB], rescue_fields={AVB: {MetadataField.ACTORS}})
        assert [a.name for a in result.metadata.actors] == ["女優乙", "女優丙"]
        assert result.actor_sources == {}  # 名单本身就取自 avbase (原来源只列男优 = 没有演员), 不是「补入」
        assert not result.excluded_sources
        assert result.rescue_accepted == [AVB]

    @pytest.mark.asyncio
    async def test_engine_keeps_a_rescue_source_whose_actor_list_alone_disagrees(self) -> None:
        # 演员不相交、其余维度一致: 兜底来源不排除 (它的简介可用); 名单之外的人只有它一个站点组列了, 进待审而不是补入
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(actors=[FilmActor(name="女優甲", gender=ActorGender.FEMALE)], plot=None)),
            AVB: MockCrawler(_rescue(actors=_unknown("女優乙"), plot="avbase 的简介")),
        }
        result = await _run(crawlers, [AVB])
        assert not result.excluded_sources
        assert [a.name for a in result.metadata.actors] == ["女優甲"]
        assert result.metadata.plot == "avbase 的简介"


def test_reference_listing_only_given_names_is_not_a_conflict() -> None:
    """SGA-145 型: 参照只写名「ひなの」、兜底来源写全名「香椎ひなの」: 同一批人, 演员不算冲突."""
    refs = build_views(
        [(DB, MediaMetadata(number=NUMBER, release="2018-08-19", title="標題の長い作品名", actors=_unknown("ひなの")))]
    )
    meta = MediaMetadata(number=NUMBER, release="2018-08-19", title="標題の長い作品名", actors=_unknown("香椎ひなの"))
    verdict = judge_rescue(WB, meta, refs)
    assert verdict.accepted and Dimension.ACTORS not in verdict.conflict


class TestReissueDate:
    """再发 / 再贩日期 (同片不同发行): 一个参照的日期晚于兜底来源、而至少两个别的独立组与兜底来源日期一致时, 不算日期冲突 (KNAM-042)."""

    def _views(self, dmm_date: str):
        return build_views(
            [
                (DMM, MediaMetadata(number=NUMBER, release=dmm_date, actors=_unknown("女優甲"))),
                (DB, MediaMetadata(number=NUMBER, release="2021-06-27", actors=_unknown("女優甲"))),
                (BUS, MediaMetadata(number=NUMBER, release="2021-06-27", actors=_unknown("女優甲"))),
            ]
        )

    def test_later_reissue_date_does_not_exclude(self) -> None:
        meta = MediaMetadata(number=NUMBER, release="2021-06-27", actors=_unknown("女優甲"))
        verdict = judge_rescue(WB, meta, self._views("2022-11-01"))
        assert verdict.accepted and Dimension.DATE not in verdict.conflict

    def test_earlier_conflicting_date_still_excludes(self) -> None:
        meta = MediaMetadata(number=NUMBER, release="2021-06-27", actors=_unknown("女優甲"))
        verdict = judge_rescue(WB, meta, self._views("2019-01-01"))
        assert not verdict.accepted


class TestChoose:
    def test_single_value(self) -> None:
        choice = choose_scalar(MetadataField.SERIES, [(WB, "シリーズ")])
        assert choice is not None and choice.status is ScalarStatus.SINGLE and choice.order == (WB,)

    def test_two_agreeing_pick_the_first_and_remember_both(self) -> None:
        choice = choose_scalar(MetadataField.PLOT, [(WB, "あらすじ。 です"), (WBO, "あらすじ。です")])
        assert choice is not None and choice.status is ScalarStatus.AGREED
        assert choice.order[0] == WB and choice.supporters == (WB, WBO)

    def test_disagreement_takes_the_first_in_route_order(self) -> None:
        choice = choose_scalar(MetadataField.SERIES, [(WB, "シリーズ甲"), (WBO, "全然別のシリーズ乙")])
        assert choice is not None and choice.status is ScalarStatus.DISAGREED
        assert choice.order == (WB, WBO) and choice.supporters == (WB,)

    def test_majority_group_wins_over_the_first_source(self) -> None:
        choice = choose_scalar(MetadataField.SERIES, [(WB, "孤立"), (WBO, "多数派"), (AVB, "多数派")])
        assert choice is not None and choice.status is ScalarStatus.DISAGREED
        assert choice.order[0] == WBO and choice.supporters == (WBO, AVB)

    def test_dates_use_the_identity_tolerance(self) -> None:
        near = choose_scalar(MetadataField.RELEASE, [(WB, "2018-08-19"), (WBO, "2018-09-30")])
        far = choose_scalar(MetadataField.RELEASE, [(WB, "2018-08-19"), (WBO, "2018-12-31")])
        assert near is not None and near.status is ScalarStatus.AGREED
        assert far is not None and far.status is ScalarStatus.DISAGREED

    def test_runtime_tolerance(self) -> None:
        assert choose_scalar(MetadataField.RUNTIME, [(WB, 148), (WBO, 150)]).status is ScalarStatus.AGREED  # type: ignore[union-attr]
        assert choose_scalar(MetadataField.RUNTIME, [(WB, 148), (WBO, 90)]).status is ScalarStatus.DISAGREED  # type: ignore[union-attr]

    def test_tags_without_agreement_are_recorded_as_disagreement(self) -> None:
        choice = choose_scalar(MetadataField.TAGS, [(WB, ["甲"]), (WBO, ["乙"])])
        assert choice is not None and choice.status is ScalarStatus.DISAGREED and choice.order[0] == WB

    def test_actor_consensus(self) -> None:
        both = consensus_actors([(WB, _unknown("甲", "乙")), (WBO, _unknown("乙", "丙"))])
        assert [(a.name, keys) for a, keys in both.adopted] == [("乙", (WB, WBO))]
        none = consensus_actors([(WB, _unknown("甲")), (WBO, _unknown("丙"))])
        assert none.adopted == [] and none.contradict
        one = consensus_actors([(WB, _unknown("甲")), (WBO, [MALE])])  # 男优名单不算一个来源
        assert one.single and [a.name for a, _ in one.adopted] == ["甲"]
        assert consensus_actors([]).adopted == []

    # (fork) 同一个人按写法 / 括号别名 / 演员库唯一命中的实体认: 一个站写艺名、另一个站写她的另一个艺名不算矛盾.
    @pytest.mark.parametrize(
        ("first", "second", "identity", "adopted"),
        [
            pytest.param(
                ["高梨りの"],
                ["倉野遥"],
                {"高梨りの": [1], "倉野遥": [1]},
                [("高梨りの", (WB, WBO))],
                id="同一实体的两个艺名",
            ),
            pytest.param(["甲"], ["乙"], {"甲": [1], "乙": [2]}, [], id="不同实体仍矛盾"),
            pytest.param(["甲"], ["乙"], {"甲": [], "乙": []}, [], id="同名多人没有id不算同一人"),
            pytest.param(["甲"], ["乙（甲）"], {}, [("甲", (WB, WBO))], id="括号别名按写法认"),
            pytest.param(["高梨りの"], ["倉野遥"], {}, [], id="不给演员库只比写法"),
        ],
    )
    def test_actor_consensus_uses_actor_identity(
        self,
        first: list[str],
        second: list[str],
        identity: dict[str, list[int]],
        adopted: list[tuple[str, tuple[str, ...]]],
    ) -> None:
        entities = {name: ActorEntity(ids=frozenset(ids)) for name, ids in identity.items()}
        out = consensus_actors([(WB, _unknown(*first)), (WBO, _unknown(*second))], entities)
        assert [(a.name, keys) for a, keys in out.adopted] == adopted
        assert out.contradict is (not adopted)

    def test_actor_order_follows_the_first_source_then_later_shared_ones(self) -> None:
        out = consensus_actors(
            [(WB, _unknown("甲", "乙", "丙")), (WBO, _unknown("丁", "丙", "乙")), (AVB, _unknown("丁", "丙"))]
        )
        assert [a.name for a, _ in out.adopted] == ["乙", "丙", "丁"]


class TestEngineCrossVerification:
    @pytest.mark.asyncio
    async def test_actors_two_sources_adopt_only_the_shared_names(self) -> None:
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(_rescue(actors=_unknown("女優乙", "女優丙"))),
            WBO: MockCrawler(_rescue(actors=_unknown("女優丙", "女優丁"))),
        }
        result = await _run(crawlers, [WB, WBO])
        assert [a.name for a in result.metadata.actors] == ["女優丙"]
        assert result.actor_sources == {"女優丙": [WBO]}  # wayback_dmm 只列男优 = 没有演员
        assert result.rescue_fields["actors"] == [WB, WBO]
        assert not [n for n in result.rescue_notes if n["field"] == "actors"]

    @pytest.mark.asyncio
    async def test_actors_two_sources_naming_one_person_differently_are_adopted(self) -> None:
        """(fork) 两个兜底站各写同一位演员的不同艺名 (演员库里是同一实体): 算两个来源一致, 采用第一个站的写法."""
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(_rescue(actors=_unknown("女優乙"))),
            WBO: MockCrawler(_rescue(actors=_unknown("女優乙の旧名"))),
        }

        async def lookup(names: object) -> dict[str, ActorEntity]:
            return {"女優乙": ActorEntity(ids=frozenset({7})), "女優乙の旧名": ActorEntity(ids=frozenset({7}))}

        result = await _run(crawlers, [WB, WBO], load_actor_identity=lookup)
        assert [a.name for a in result.metadata.actors] == ["女優乙"]
        assert not [n for n in result.rescue_notes if n["field"] == "actors"]

    @pytest.mark.asyncio
    async def test_actors_two_sources_without_any_shared_name_are_not_adopted(self) -> None:
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(_rescue(actors=_unknown("女優乙"))),
            WBO: MockCrawler(_rescue(actors=_unknown("女優丁"))),
        }
        result = await _run(crawlers, [WB, WBO])
        assert [a.name for a in result.metadata.actors] == []  # 只有男演员: 空名单, 不留男演员
        assert "actors" not in result.rescue_fields and result.actor_sources == {}
        (note,) = [n for n in result.rescue_notes if n["field"] == "actors"]
        assert note["kind"] == "actors_contradict"
        assert note["values"] == {WB: ["女優乙"], WBO: ["女優丁"]}

    @pytest.mark.asyncio
    async def test_actors_single_source_is_adopted_with_a_notice(self) -> None:
        class Missing:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.NOT_FOUND)

        crawlers = {**_male_only_main(), WB: MockCrawler(_rescue(actors=_unknown("女優乙"))), WBO: Missing()}
        result = await _run(crawlers, [WB, WBO])
        assert [a.name for a in result.metadata.actors] == ["女優乙"]
        (note,) = [n for n in result.rescue_notes if n["field"] == "actors"]
        assert note["kind"] == "single_source" and note["chosen"] == WB
        assert [r["status"] for r in result.rescue_report] == ["accepted", "not_found"]

    @pytest.mark.asyncio
    async def test_actors_empty_list_is_filled_from_the_agreeing_names(self) -> None:
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(actors=[])),
            WB: MockCrawler(_rescue(actors=_unknown("女優乙", "女優丙"))),
            WBO: MockCrawler(_rescue(actors=_unknown("女優丙", "女優乙"))),
        }
        result = await _run(crawlers, [WB, WBO])
        assert [a.name for a in result.metadata.actors] == ["女優乙", "女優丙"]
        assert result.metadata.field_sources["actors"] == WB
        assert result.rescue_fields["actors"] == [WB, WBO]

    @pytest.mark.asyncio
    async def test_scalars_agree_disagree_single(self) -> None:
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(
                _rescue(plot="同じあらすじ", series="シリーズ甲", studio="片商甲", thumb_urls=["http://wb/t.jpg"])
            ),
            WBO: MockCrawler(_rescue(plot="同じあらすじ", series="全然別のシリーズ乙", publisher="発行乙")),
        }
        result = await _run(crawlers, [WB, WBO])
        meta = result.metadata
        # 一致: 采用第一个, 两个来源都记下, 没有提示.
        assert meta.plot == "同じあらすじ" and meta.field_sources["plot"] == WB
        assert result.rescue_fields["plot"] == [WB, WBO]
        # 不一致: 取靠前的 (WB), 写一条分歧.
        assert meta.series == "シリーズ甲" and meta.field_sources["series"] == WB
        disagreement = next(n for n in result.rescue_notes if n["field"] == "series")
        assert disagreement["kind"] == "field_disagreement" and disagreement["chosen"] == WB
        assert disagreement["values"] == {WB: "シリーズ甲", WBO: "全然別のシリーズ乙"}
        # 单一来源: 采用并提示.
        assert meta.studio == "片商甲" and meta.publisher == "発行乙"
        singles = {n["field"]: n["chosen"] for n in result.rescue_notes if n["kind"] == "single_source"}
        assert singles["studio"] == WB and singles["publisher"] == WBO
        # 图片类: 靠前第一个有的, 不做表决, 也没有提示.
        assert meta.thumb_urls == ["http://db/t.jpg"] or meta.thumb_urls == ["http://wb/t.jpg"]
        assert not [n for n in result.rescue_notes if n["field"] == "thumb_urls"]

    @pytest.mark.asyncio
    async def test_images_take_the_first_source_that_has_them(self) -> None:
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(_rescue(poster_urls=[])),
            WBO: MockCrawler(_rescue(poster_urls=["http://wbo/p.jpg"])),
            AVB: MockCrawler(_rescue(poster_urls=["http://avb/p.jpg"])),
        }
        result = await _run(crawlers, [WB, WBO, AVB])
        assert result.metadata.poster_urls == ["http://wbo/p.jpg"]
        assert result.rescue_fields["poster_urls"] == [WBO]

    @pytest.mark.asyncio
    async def test_dates_within_tolerance_are_consistent(self) -> None:
        main = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(release=None, actors=[ACTRESS])),
            BUS: MockCrawler(_film(release=None, actors=[ACTRESS])),
        }
        crawlers = {
            **main,
            WB: MockCrawler(_rescue(release="2018-08-19", plot="あらすじ")),
            WBO: MockCrawler(_rescue(release="2018-09-30", plot="あらすじ")),
        }
        result = await _run(crawlers, [WB, WBO])
        assert result.metadata.release == "2018-08-19" and result.rescue_fields["release"] == [WB, WBO]
        assert not [n for n in result.rescue_notes if n["field"] == "release"]

    @pytest.mark.asyncio
    async def test_a_later_site_is_judged_against_earlier_accepted_rescue_results(self) -> None:
        # 前两段没有日期可比; 第二个兜底站与第一个 (已通过) 的日期差一年: 丢弃, 理由里有第一个站.
        main = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(release=None, actors=[ACTRESS])),
            BUS: MockCrawler(_film(release=None, actors=[ACTRESS])),
        }
        crawlers = {
            **main,
            WB: MockCrawler(_rescue(release="2018-08-19", plot="早いあらすじ")),
            WBO: MockCrawler(_rescue(release="2013-02-01", plot="遅いあらすじ")),
        }
        result = await _run(crawlers, [WB, WBO])
        record = next(item for item in result.excluded_sources if item["site"] == WBO)
        assert record["reason"] == "rescue_conflict" and WB in record["conflicts_with"]
        assert result.metadata.plot == "早いあらすじ" and result.metadata.field_sources["plot"] == WB
        assert result.rescue_accepted == [WB]

    @pytest.mark.asyncio
    async def test_report_lists_every_site_with_status_reason_and_fields(self) -> None:
        class Down:
            async def fetch(self, query, options=None):
                raise SourceError(FailureReason.NETWORK, detail="连不上")

        other = _rescue(release="2013-02-01", runtime=90, actors=_unknown("別人"))
        crawlers = {
            **_male_only_main(),
            WB: MockCrawler(_rescue(plot="あらすじ")),
            WBO: MockCrawler(other),
            AVB: Down(),
            "avwiki": MockCrawler(_rescue(plot="あらすじ")),
        }
        result = await _run(crawlers, [WB, WBO, AVB, "avwiki"])
        by_site = {r["site"]: r for r in result.rescue_report}
        assert by_site[WB]["status"] == "accepted" and "plot" in by_site[WB]["fields"]
        assert by_site[WBO]["status"] == "discarded" and by_site[WBO]["reason"] == "rescue_conflict"
        assert by_site[AVB]["status"] == "failed"
        assert by_site["avwiki"]["status"] == "accepted" and "plot" in by_site["avwiki"]["fields"]
        assert result.rescue_accepted == [WB, "avwiki"]
        assert result.rescue_sources == [WB, WBO, AVB, "avwiki"]

    @pytest.mark.asyncio
    async def test_skipped_sites_are_reported_with_the_reason(self) -> None:
        full = _film(
            plot="x", poster_urls=["p"], thumb_urls=["t"], extrafanart=["e"], series="s", tags=["t"]
        ).model_copy(update={"actors": [FilmActor(name=ACTRESS, gender=ActorGender.FEMALE)]})
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(full),
            WB: MockCrawler(_rescue()),
            AVB: MockCrawler(_rescue()),
        }
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, DB]),
            rescue_sites=[WB, AVB],
            rescue_fields={WB: {MetadataField.PLOT}, AVB: set()},
        )
        by_site = {r["site"]: r for r in result.rescue_report}
        assert by_site[WB]["status"] == "skipped" and by_site[WB]["reason"] == "nothing_to_fill"
        assert by_site[AVB]["status"] == "skipped" and by_site[AVB]["reason"] == "no_allowed_fields"

    @pytest.mark.asyncio
    async def test_timeout_reports_unreached_sites_and_still_adopts_what_arrived(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(engine, "RESCUE_TIMEOUT", 0.3)

        class Slow:
            async def fetch(self, query, options=None):
                await asyncio.sleep(30)

        crawlers = {**_male_only_main(), WB: MockCrawler(_rescue(plot="先到的简介")), WBO: Slow(), AVB: Slow()}
        result = await _run(crawlers, [WB, WBO, AVB])
        assert result.metadata.plot == "先到的简介"
        by_site = {r["site"]: r["status"] for r in result.rescue_report}
        assert by_site[WB] == "accepted" and by_site[WBO] == "timeout" and by_site[AVB] == "timeout"


class TestSingleSourceCast:
    """(fork) 名单为空、只有一个兜底站给出的人 (清单 R-01 / B-25, 用户 12-27): 没有冲突就采用并记依据, 有冲突待审并写明哪一种."""

    @staticmethod
    async def _fill(
        names: tuple[str, ...], verdict: str = "unknown", title: str | None = None, *, ambiguous: bool = False
    ):
        async def check(ids_by_name):
            return {name: (verdict, frozenset()) for name in ids_by_name}

        async def load(wanted):
            return {n: ActorEntity(ambiguous=True, candidates=frozenset({1, 2})) for n in wanted if n in names}

        kw: dict[str, object] = {"actors": _unknown(*names)}
        main = _male_only_main()
        if title is not None:
            kw["title"] = title
            main = {DMM: MockCrawler(None), DB: MockCrawler(_film(actors=[MALE], title=title))}
        crawlers = {**main, WB: MockCrawler(_rescue(**kw))}
        extra: dict[str, object] = {"load_actor_identity": load} if ambiguous else {}
        return await _run(crawlers, [WB], check_costar_identity=check, **extra)

    @staticmethod
    def _entries(result) -> list[tuple[str, str, str | None]]:
        return [(c["name"], c["status"], c["reason"]) for c in result.costars]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "verdict", "reason"),
        [
            pytest.param("女優乙花子", "profiled", "profile_backed", id="有资料"),
            pytest.param("女優乙花子", "unknown", "single_source_no_conflict", id="库里没确认不算冲突"),
            pytest.param("RICA", "profiled", "profile_backed", id="短名只对应一位"),
            pytest.param("RICA", "unknown", "single_source_no_conflict", id="短名库里没确认"),
        ],
    )
    async def test_no_conflict_is_adopted_with_its_basis(self, name: str, verdict: str, reason: str) -> None:
        result = await self._fill((name,), verdict)
        assert [a.name for a in result.metadata.actors] == [name]
        assert self._entries(result) == [(name, "adopted", reason)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["女優乙花子", "RICA"])
    async def test_a_name_shared_by_several_actors_waits(self, name: str) -> None:
        result = await self._fill((name,), ambiguous=True)
        assert result.metadata.actors == []
        assert self._entries(result) == [(name, "pending", "identity_ambiguous")]

    @pytest.mark.asyncio
    async def test_recorded_counter_evidence_waits(self) -> None:
        result = await self._fill(("女優乙花子",), "suspect")
        assert result.metadata.actors == []
        assert self._entries(result) == [("女優乙花子", "pending", "identity_suspect")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verdict", ["profiled", "unknown"])
    async def test_headcount_in_the_title_must_match(self, verdict: str) -> None:
        title = "美しい2人の共演作品スペシャル"
        result = await self._fill(("女優乙花子", "女優丙花子", "女優丁花子"), verdict, title)
        assert result.metadata.actors == []
        assert {c["reason"] for c in result.costars} == {"count_mismatch"}

    @pytest.mark.asyncio
    async def test_conflicts_cannot_be_checked_so_the_name_waits(self) -> None:
        async def check(ids_by_name):
            raise RuntimeError("db busy")

        crawlers = {**_male_only_main(), WB: MockCrawler(_rescue(actors=_unknown("女優乙花子")))}
        result = await _run(crawlers, [WB], check_costar_identity=check)
        assert result.metadata.actors == []
        assert self._entries(result) == [("女優乙花子", "pending", "single_source")]


@pytest.mark.asyncio
async def test_empty_cast_only_site_is_not_asked_for_actors_when_a_woman_is_listed() -> None:
    """(fork) jav321 抄自别处: 名单里已有女优时不向它要演员 (不参与共演缺口)."""
    listed = {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(actors=[ACTRESS])),
        "jav321": MockCrawler(_rescue(actors=_unknown("女優丙花子"))),
    }
    result = await _run(listed, ["jav321"], rescue_fields={"jav321": [MetadataField.ACTORS]})
    assert [a.name for a in result.metadata.actors] == [ACTRESS]
    assert "jav321" not in result.rescue_accepted


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.asyncio
async def test_named_empty_cast_only_site_never_votes_on_a_listed_cast(listed: bool) -> None:
    """(fork) avwikidb 被点名问到: 名单里已有女优时结果只存快照 (不补人、不记共演); 名单空时照常补."""
    site = MockCrawler(_rescue(actors=_unknown("女優丙花子")))
    crawlers = {
        DMM: MockCrawler(None),
        DB: MockCrawler(_film(actors=[ACTRESS] if listed else [MALE])),
        "avwikidb": site,
    }
    with engine.asked_rescue_sites(["avwikidb"]):
        result = await _run(crawlers, ["avwikidb"], rescue_fields={"avwikidb": [MetadataField.ACTORS]})
    names = [a.name for a in result.metadata.actors]
    assert ("女優丙花子" in names) is not listed
    if listed:
        assert result.costars == []
    assert "avwikidb" in result.metadata.raw
