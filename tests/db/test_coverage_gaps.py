"""(fork, Q336) 反证缺口: 判定与改写前的 ``_film_missing_in_covered_period`` 一字不变, 另核缺口内容."""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import Actor, ActorIdentityRecord
from amane.db.repos.costars import HAND_EDITED_FILM_SITES, TIME_ORDERED_FILM_SITES, CostarsRepoMixin
from amane.lineage.cast_changes import HighBasis, LowBasis

if TYPE_CHECKING:
    from amane.db.repository import Repository

_ORDERED = min(TIME_ORDERED_FILM_SITES)
_HAND = min(HAND_EDITED_FILM_SITES)
_OTHER = "site_without_order"


def _before_rewrite(
    accepted: Sequence[ActorIdentityRecord],
    raws: Mapping[int, dict[str, Any]],
    release: str | None,
    library_dates: Mapping[tuple[int, str], Sequence[str]],
) -> bool:
    """改写前的函数体 (原样), 当作判定的基准."""
    if not release:
        return False
    for rec in accepted:
        snap = raws.get(rec.actor_id, {}).get(rec.site) or {}
        if not snap.get("film_numbers"):
            continue
        if rec.site in HAND_EDITED_FILM_SITES or (
            rec.site not in TIME_ORDERED_FILM_SITES and not snap.get("films_complete")
        ):
            continue
        dates = [d for d in library_dates.get((rec.actor_id, rec.site), ()) if d]
        oldest = snap.get("films_oldest")
        lows = [d for d in (oldest, *dates) if d]
        if not lows:
            continue
        low = min(lows)
        fetched = snap.get("fetched_at") or rec.snapshot_fetched_at or rec.assessed_at.isoformat()
        highs = [str(d)[:10] for d in (fetched, max(dates) if dates else None) if d]
        if highs and low <= release <= min(highs):
            return True
    return False


def _record(site: str, *, snapshot_fetched_at: str | None = None, actor_id: int = 1) -> ActorIdentityRecord:
    return ActorIdentityRecord(
        actor_id=actor_id,
        site=site,
        evidence="confirmed",
        status="accepted",
        snapshot_fetched_at=snapshot_fetched_at,
        assessed_at=datetime(2024, 6, 1, tzinfo=UTC),
    )


def test_new_and_old_judgment_agree_on_every_combination() -> None:
    sites = [_ORDERED, _HAND, _OTHER]
    releases = [None, "", "2009-01-01", "2015-03-01", "2019-12-31", "2024-05-01", "2030-01-01"]
    snapshots: list[dict[str, Any]] = [
        {},
        {"film_numbers": []},
        {"film_numbers": ["AB-1"]},
        {"film_numbers": ["AB-1"], "films_oldest": "2012-01-01"},
        {"film_numbers": ["AB-1"], "films_oldest": "2012-01-01", "films_complete": True},
        {"film_numbers": ["AB-1"], "films_oldest": "2012-01-01", "fetched_at": "2020-01-01T00:00:00"},
        {"film_numbers": ["AB-1"], "films_complete": True},
        {"film_numbers": "not-a-list", "films_oldest": "2012-01-01"},
    ]
    fetched = [None, "2018-01-01"]
    libraries: list[list[str]] = [[], ["2016-01-01"], ["2010-05-05", "2022-02-02"], ["2025-01-01"]]
    seen: set[bool] = set()
    for site, release, snap, at, dates in itertools.product(sites, releases, snapshots, fetched, libraries):
        records = [_record(site, snapshot_fetched_at=at)]
        raws = {1: {site: snap}}
        library = {(1, site): dates}
        expected = _before_rewrite(records, raws, release, library)
        seen.add(expected)
        gaps = CostarsRepoMixin._coverage_gaps(records, raws, release, library, number="AB-5")
        assert bool(gaps) == expected, (site, release, snap, at, dates)
        assert CostarsRepoMixin._film_missing_in_covered_period(records, raws, release, library) == expected
    assert seen == {True, False}


def test_gap_names_site_period_basis_and_neighbors() -> None:
    listed = ["AB-880", "AB-881", "AB-884", "AB-887", "AB-889", "CD-885"]
    raws = {
        1: {
            _ORDERED: {
                "film_numbers": listed,
                "films_oldest": "2017-09-02",
                "fetched_at": "2024-03-01T08:00:00",
                "source_url": "https://example.invalid/p/1",
            }
        }
    }
    [gap] = CostarsRepoMixin._coverage_gaps([_record(_ORDERED)], raws, "2020-05-05", {}, number="AB-886")
    assert (gap.site, gap.actor_id, gap.url) == (_ORDERED, 1, "https://example.invalid/p/1")
    assert (gap.low, gap.low_basis) == ("2017-09-02", LowBasis.FILMS_OLDEST)
    assert (gap.high, gap.high_basis) == ("2024-03-01", HighBasis.CONTENT_FETCHED_AT)
    assert (gap.release, gap.listed_count) == ("2020-05-05", len(listed))
    assert gap.neighbors == ("AB-884", "AB-887")


@pytest.mark.parametrize(
    ("snap", "record_fetched", "dates", "high", "basis"),
    [
        ({}, "2023-01-01", [], "2023-01-01", HighBasis.RECORD_SNAPSHOT_FETCHED_AT),
        ({}, None, [], "2024-06-01", HighBasis.ASSESSED_AT),
        ({"fetched_at": "2024-01-01"}, None, ["2016-01-01", "2022-07-07"], "2022-07-07", HighBasis.LIBRARY_LATEST),
    ],
)
def test_high_basis(
    snap: dict[str, Any], record_fetched: str | None, dates: list[str], high: str, basis: HighBasis
) -> None:
    raws = {1: {_ORDERED: {"film_numbers": ["AB-1"], "films_oldest": "2012-01-01", **snap}}}
    [gap] = CostarsRepoMixin._coverage_gaps(
        [_record(_ORDERED, snapshot_fetched_at=record_fetched)], raws, "2020-01-01", {(1, _ORDERED): dates}
    )
    assert (gap.high, gap.high_basis) == (high, basis)
    assert gap.neighbors == ()  # 没给番号不算相邻


def test_every_covering_site_is_listed() -> None:
    snap = {"film_numbers": ["AB-1"], "films_oldest": "2012-01-01", "films_complete": True}
    raws = {1: {_ORDERED: snap, _OTHER: snap}}
    gaps = CostarsRepoMixin._coverage_gaps([_record(_ORDERED), _record(_OTHER)], raws, "2020-01-01", {})
    assert [g.site for g in gaps] == [_ORDERED, _OTHER]


async def _actor_with_page(repo: Repository, numbers: list[str]) -> int:
    await repo.upsert_metadata(number="NOW-002", release="2020-05-05", actors=["老演员"])
    async with repo._write_session() as session:
        from sqlmodel import select

        actor = (await session.exec(select(Actor).where(Actor.name == "老演员"))).one()
        assert actor.id
        actor.raw = {_ORDERED: {"film_numbers": numbers, "films_oldest": "2015-01-01", "fetched_at": "2024-01-01"}}
        session.add(actor)
        session.add(ActorIdentityRecord(actor_id=actor.id, site=_ORDERED, evidence="confirmed", status="accepted"))
        await session.commit()
        return actor.id


@pytest.mark.asyncio
async def test_repository_method_reports_only_counter_evidence(repo: Repository) -> None:
    actor_id = await _actor_with_page(repo, ["NOW-001", "NOW-003"])
    meta = await repo.get_metadata_by_number("NOW-002")
    assert meta is not None and meta.id is not None
    wanted = {"老演员": {actor_id}, "没有此人": set[int]()}
    found = await repo.costar_coverage_gaps(wanted, "NOW-002", exclude_metadata_id=meta.id)
    assert list(found) == ["老演员"]
    assert found["老演员"][0].neighbors == ("NOW-001", "NOW-003")
    verdicts = await repo.costar_identity_check(wanted, "NOW-002", exclude_metadata_id=meta.id)
    assert verdicts["老演员"] == ("unknown", frozenset())
    # 作品表里有本片: 没有反证
    assert await repo.costar_coverage_gaps({"老演员": {actor_id}}, "NOW-001", exclude_metadata_id=meta.id) == {}
