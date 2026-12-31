"""(fork) 多源交叉核对: HMV 的出演者只作佐证 (清单 A-39); 发售日、兜底标签、系列的分歧与单一来源."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import ExtraCostar, merge_actor_lists
from amane.aggregate.engine import _merged_release_review
from amane.aggregate.official_cast import hold_single_site_short_names
from amane.aggregate.release_dates import DateSource, ReleaseReview, pick_dates
from amane.aggregate.rescue import (
    CostarIdentity,
    CostarReason,
    CostarStatus,
    consensus_actors,
    judge_costar,
)
from amane.aggregate.series_gate import SeriesCensus, build_series_gate
from amane.config import HotSettings
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.db.models import CostarRecord
from amane.db.models import CostarStatus as StoredStatus
from amane.enums import ActorGender, MetadataField, SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.rule_targets import _hmv_cast_films
from amane.lineage.recompute import _gate_rejection
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import DMM, NUMBER, _full_dmm, _priority

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.db.repository import Repository
    from amane.handlers.scrape_sandbox import SandboxOutcome
    from amane.media import ResourceStore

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
    census = SeriesCensus(unavailable=True)
    gate = build_series_gate([("javdb", "系列甲")], titles=["別の片名"], tags=[], census=census, number="X-1")
    assert gate.allowed == set() and "读取失败" in gate.rejected["javdb"]


@pytest.mark.asyncio
async def test_a_failed_census_read_is_marked_unavailable() -> None:
    async def broken() -> SeriesCensus:
        raise RuntimeError("db")

    handler = cast("ScrapeHandler", SimpleNamespace(_repo=SimpleNamespace(series_census=broken)))
    census = await ScrapeHandler._series_census(handler)
    assert census.unavailable


@pytest.mark.asyncio
async def test_rejection_without_statistics_is_not_a_gate_rejection() -> None:
    dmm = _full_dmm().model_copy(update={"series": None})
    other = MediaMetadata(number=NUMBER, series="系列甲")
    result = await aggregate(
        SearchQuery(NUMBER),
        {DMM: MockCrawler(dmm), HMV: MockCrawler(other)},
        _priority([DMM, HMV]),
        series_census=SeriesCensus(unavailable=True),
    )
    notes = result.field_notes[str(MetadataField.SERIES)]
    assert result.metadata.series is None
    assert notes and all(n.startswith("census_unavailable:") for n in notes)
    outcome = cast("SandboxOutcome", SimpleNamespace(field_notes=result.field_notes, written_raw=result.raw))
    assert _gate_rejection(outcome, "series", "系列甲", None) == {}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("site", "offered", "expected"),
    [("javdb", "系列乙", "系列甲"), ("javdb", None, "系列甲"), ("dmm", None, "系列甲"), ("dmm", "系列乙", "系列乙")],
)
async def test_stored_series_survives_a_failed_census_read(
    repo: Repository,
    resource_store: ResourceStore,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
    offered: str | None,
    expected: str,
) -> None:
    class _Site:
        async def fetch(self, query: Any, options: Any = None) -> MediaMetadata:
            return MediaMetadata(number=NUMBER, title="作品の題名", series=offered)

    class _Factory:
        async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
            return {name: _Site() for name in names if name == site}

    async def broken(*, fresh: bool = False) -> SeriesCensus:
        raise RuntimeError("db")

    await repo.upsert_metadata(number=NUMBER, series="系列甲", field_sources={"series": "javdb"})
    monkeypatch.setattr(repo, "series_census", broken)
    handler = ScrapeHandler(repo=repo, factory=_Factory(), resource_store=resource_store, pipeline_config=HotSettings())
    result = await handler.handle(ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED))
    assert result.success is True, result.error
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.series == expected
    assert meta.field_sources["series"] == ("javdb" if expected == "系列甲" else site)


@pytest.mark.asyncio
async def test_hmv_names_beside_a_placeholder_list_wait_for_review() -> None:
    full = _full_dmm()
    dmm = full.model_copy(update={"actors": _f("素人4名")})
    hmv = MediaMetadata(number=NUMBER, title=full.title, release=full.release, runtime=full.runtime, actors=_f(A, B))
    result = await aggregate(SearchQuery(NUMBER), {DMM: MockCrawler(dmm), HMV: MockCrawler(hmv)}, _priority([DMM, HMV]))
    assert not {a.name for a in result.metadata.actors} & {A, B}
    assert {e["name"]: e["reason"] for e in result.costars} == {A: "reference_only", B: "reference_only"}


class TestCorroborateOnlyEdges:
    def test_an_hmv_list_does_not_cost_the_only_other_source_its_short_name(self) -> None:
        kept, held = hold_single_site_short_names([("javbus", _f("ゆい")), (HMV, _f(A))], {})
        assert held == []
        assert [a.name for a in kept[0][1]] == ["ゆい"]

    @pytest.mark.asyncio
    async def test_only_hmv_left_after_short_names_are_held(self) -> None:
        dmm = _full_dmm().model_copy(update={"actors": _f("ゆい")})
        javbus = MediaMetadata(number=NUMBER, actors=_f("まい"))
        hmv = MediaMetadata(number=NUMBER, actors=_f(B))
        result = await aggregate(
            SearchQuery(NUMBER),
            {DMM: MockCrawler(dmm), SiteName.JAVBUS: MockCrawler(javbus), HMV: MockCrawler(hmv)},
            _priority([DMM, SiteName.JAVBUS, HMV]),
        )
        assert result.metadata.actors == []
        assert MetadataField.ACTORS not in result.field_sources
        assert {e["name"] for e in result.costars} == {"ゆい", "まい", B}


class TestStoreDateReview:
    def test_streaming_ahead_of_the_disc_stays_out_after_switching_to_the_store_date(self) -> None:
        earlier = ReleaseReview("2015-05-01", "javbus", {"dmm": "2020-07-19"})
        sources = [
            DateSource("javbus", None, None, "2015-05-01"),
            DateSource("dmm", "2020-07-19", "2020-01-01"),
            DateSource("mgstage", None, "2020-01-01"),
        ]
        merged = _merged_release_review(earlier, None, ("2020-07-19", "dmm"), sources)
        assert merged is not None and merged.others == {"javbus": "2015-05-01"}
        earlier = ReleaseReview("2020-01-01", "mgstage", {"dmm": "2020-07-19"})
        assert _merged_release_review(earlier, None, ("2020-07-19", "dmm"), sources) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_targets_pick_films_whose_hmv_snapshot_lists_a_cast(repo: Repository) -> None:
    listed = await repo.upsert_metadata(number="AAA-001", raw={"hmv": {"actors": [{"name": A}]}})
    await repo.upsert_metadata(number="AAA-002", raw={"hmv": {"actors": []}})
    await repo.upsert_metadata(number="AAA-003", raw={"dmm": {"actors": [{"name": A}]}})
    assert await _hmv_cast_films(repo, cast("Any", None), None) == {listed.id}


@pytest.mark.asyncio(loop_scope="function")
async def test_a_name_only_hmv_listed_is_left_out_of_identity_evidence(repo: Repository) -> None:
    film = await repo.upsert_metadata(number="AAA-004")
    assert film.id is not None
    record = CostarRecord(
        metadata_id=film.id,
        name=A,
        status=StoredStatus.PENDING,
        reason=CostarReason.REFERENCE_ONLY,
        sources=[HMV],
        groups=[HMV],
    )
    async with repo._session() as session:
        session.add(record)
        await session.commit()
        assert await repo._reference_only_keys(session, [film.id])
