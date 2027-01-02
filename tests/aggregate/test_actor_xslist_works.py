"""(fork) xslist 是资料被动的站, 但作品表在身份判断里与别的站同等算数 (``WORKS_WITNESS_SITES``)."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from amane.aggregate.actor_identity import (
    Evidence,
    FilmRefs,
    SiteStatus,
    build_film_refs,
    merge_actor_checked,
    resolve_site_results,
)
from amane.aggregate.actor_second_evidence import Side, find_second_evidence
from amane.crawlers.actor import ActorMetadata

_NAME = "山田花子"
_OTHER = "別名良子"
_ORDER = ["minnano", "javdb", "av_league", "xslist"]
_WORKS = ["AAA-001", "AAA-002", "AAA-003"]


def _page(name: str = _NAME, birthday: str | None = None, **fields: object) -> ActorMetadata:
    return ActorMetadata.model_validate({"name": name, "birthday": birthday, **fields})


def _refs(*numbers: str) -> FilmRefs:
    return build_film_refs((number, (), None) for number in numbers)


def _resolve(results: Mapping[str, ActorMetadata | None], refs: FilmRefs | None = None):
    return resolve_site_results(results, refs or FilmRefs(), display_name=_NAME, order=_ORDER)


def test_works_shared_with_a_verified_page_release_xslist() -> None:
    results = {"javdb": _page(film_numbers=_WORKS), "xslist": _page(_OTHER, film_numbers=_WORKS)}
    refs = {"javdb": _refs("AAA-001"), "xslist": _refs("ZZZ-999")}
    resolution = resolve_site_results(results, refs, display_name=_NAME, order=_ORDER)
    assert resolution.assessments["xslist"].evidence is Evidence.CONFIRMED
    assert resolution.assessments["xslist"].detail["cross_site_with"] == "javdb"


@pytest.mark.parametrize("overlap", [True, False])
def test_it_vouches_for_a_name_only_when_its_works_are_verified(overlap: bool) -> None:
    results = {"javdb": _page(_OTHER, height=160), "xslist": _page(_OTHER, film_numbers=_WORKS)}
    alone = _resolve({"javdb": results["javdb"]}, _refs("AAA-001" if overlap else "ZZZ-999"))
    both = _resolve(results, _refs("AAA-001" if overlap else "ZZZ-999"))
    if overlap:
        assert alone.status["javdb"] is not SiteStatus.ACCEPTED
        assert both.status["javdb"] is SiteStatus.ACCEPTED
    else:
        assert both.status["javdb"] is alone.status["javdb"]


@pytest.mark.parametrize("overlap", [True, False])
def test_it_counts_as_another_source_only_when_its_works_are_verified(overlap: bool) -> None:
    """页面主名不是她、别名里有展示名: 没有别的来源时采用, 作品核对通过的 xslist 页算别的来源."""
    results = {
        "javdb": _page(_OTHER, aliases=[_NAME], height=160),
        "xslist": _page(height=170, film_numbers=_WORKS),
    }
    resolution = _resolve(results, _refs("AAA-001" if overlap else "ZZZ-999"))
    assert resolution.status["javdb"] is (SiteStatus.UNUSED if overlap else SiteStatus.ACCEPTED)


@pytest.mark.parametrize("with_xslist", [True, False])
def test_works_shared_with_xslist_block_the_birthday_contradiction(with_xslist: bool) -> None:
    results = {
        "minnano": _page(birthday="1990-01-02", film_numbers=["BBB-001"]),
        "av_league": _page(birthday="1990-01-02", film_numbers=["BBB-001"]),
        "javdb": _page(_OTHER, birthday="1975-05-05", film_numbers=_WORKS),
    }
    if with_xslist:
        results["xslist"] = _page(_OTHER, film_numbers=_WORKS)
    resolution = _resolve(results, _refs("BBB-001"))
    assert (resolution.status["javdb"] is SiteStatus.FOREIGN) is not with_xslist


def test_verified_xslist_birthday_is_still_passive() -> None:
    results = {
        "minnano": _page(birthday="1990-01-02", film_numbers=_WORKS),
        "xslist": _page(birthday="1991-03-04", film_numbers=_WORKS),
    }
    resolution = _resolve(results, _refs("AAA-001"))
    merged = merge_actor_checked(results, resolution, profile_sites=_ORDER, image_sites=[])
    assert (merged.birthday, merged.field_sources.get("birthday")) == ("1990-01-02", "minnano")
    assert resolution.conflicts == []


def test_its_works_are_second_evidence() -> None:
    mine = Side(_NAME, {"xslist": _page(film_numbers=["CCC-001"])}, confirmed=frozenset({"xslist"}))
    theirs = Side(_OTHER, {}, films=frozenset({"ccc001"}))
    found = find_second_evidence(mine, theirs)
    assert [(e.kind, e.site) for e in found.items] == [("films", "xslist")]
    assert found.groups == {"xslist"}


def test_q283_verified_xslist_works_vouch_for_another_page() -> None:
    """(fork, Q283, 用户 12-27「全部置信判断都用」) xslist 作品表核对通过时, 替别的页面的主名作证."""
    results = {"javdb": _page(_OTHER, height=160), "xslist": _page(_OTHER, film_numbers=_WORKS)}
    assert _resolve(results, _refs("AAA-001")).status["javdb"] is SiteStatus.ACCEPTED
