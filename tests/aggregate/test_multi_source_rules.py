"""(fork) 多源交叉核对: HMV 的出演者只作佐证 (清单 A-39); 发售日、兜底标签、系列的分歧与单一来源."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import ExtraCostar, merge_actor_lists
from amane.aggregate.release_dates import DateSource, pick_dates
from amane.aggregate.rescue import CostarIdentity, CostarReason, CostarStatus, consensus_actors, judge_costar
from amane.aggregate.series_gate import SeriesCensus, build_series_gate
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, MetadataField
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import DMM, NUMBER, _full_dmm, _priority

HMV = "hmv"
A, B = "女優甲", "女優乙"


def _f(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


class TestCorroborateOnlyCast:
    def test_names_only_hmv_lists_do_not_enter(self) -> None:
        assert merge_actor_lists([(HMV, _f(A))]).actors == []
        merged = merge_actor_lists([("dmm", _f(A)), (HMV, _f(A, B))])
        assert [a.name for a in merged.actors] == [A]

    def test_hmv_is_never_the_primary_list(self) -> None:
        merged = merge_actor_lists([(HMV, _f(A, B)), ("javbus", _f(A))])
        assert merged.primary_source == "javbus"
        assert [a.name for a in merged.actors] == [A]

    def test_hmv_counts_as_a_vote_for_a_name_another_source_lists(self) -> None:
        merged = merge_actor_lists([("dmm", _f(A)), ("javbus", _f(A, B)), (HMV, _f(A, B))])
        assert [a.name for a in merged.actors] == [A, B]

    @pytest.mark.parametrize("identity", [CostarIdentity.UNKNOWN, CostarIdentity.PROFILED])
    def test_a_costar_only_hmv_lists_stays_in_review(self, identity: CostarIdentity) -> None:
        only = ExtraCostar(FilmActor(name=B), {HMV: B}, (HMV,))
        held = (CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
        assert judge_costar(only, identity, empty_cast=True) == held

    def test_rescue_consensus_ignores_a_lone_hmv_list(self) -> None:
        assert consensus_actors([(HMV, _f(A))]).adopted == []
        # 只有一份别的名单: 整份采用, HMV 只给列了的人加来源
        both = consensus_actors([("avbase", _f(A, B)), (HMV, _f(A))])
        assert [(a.name, keys) for a, keys in both.adopted] == [(A, ("avbase", HMV)), (B, ("avbase",))]

    @pytest.mark.asyncio
    async def test_film_with_only_an_hmv_list_keeps_no_cast(self) -> None:
        dmm = _full_dmm().model_copy(update={"actors": []})
        hmv = MediaMetadata(number=NUMBER, actors=_f(B))
        result = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(dmm), HMV: MockCrawler(hmv)},
            _priority([DMM, HMV]),
        )
        assert result.metadata.actors == []
        assert MetadataField.ACTORS not in result.field_sources
        assert {e["name"]: (e["status"], e["reason"]) for e in result.costars} == {B: ("pending", "reference_only")}


class TestReleaseDisagreement:
    def test_two_entity_dates_200_days_apart_go_to_review(self) -> None:
        picked = pick_dates([DateSource("dmm", "2020-01-01"), DateSource("javlibrary", "2020-07-19")])
        assert picked.physical == ("2020-01-01", "dmm")  # 值照取 (清单 A-08 首选靠前的来源)
        assert picked.review is not None and picked.review.others == {"javlibrary": "2020-07-19"}

    def test_streaming_ahead_of_the_disc_is_not_a_disagreement(self) -> None:
        picked = pick_dates(
            [DateSource("dmm", "2020-07-19", "2020-01-01"), DateSource("javbus", None, None, "2020-01-01")]
        )
        assert picked.review is None

    def test_a_single_source_without_any_other_statement_is_kept(self) -> None:
        picked = pick_dates([DateSource("dmm", "2020-01-01")])
        assert picked.physical == ("2020-01-01", "dmm") and picked.review is None


def test_a_lone_third_party_series_is_not_taken_without_library_statistics() -> None:
    gate = build_series_gate([("javdb", "系列甲")], titles=["別の片名"], tags=[], census=SeriesCensus(), number="X-1")
    assert gate.allowed == set() and "javdb" in gate.rejected
