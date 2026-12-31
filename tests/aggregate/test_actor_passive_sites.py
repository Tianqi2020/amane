"""(fork) 只接受核对的站 (``PASSIVE_SITES``: tmdb, xslist): 不替别的页面作证; tmdb 不左右生日, xslist 的生日照常投票 (Q538)."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from amane.aggregate.actor_identity import (
    FilmRefs,
    LibraryValue,
    SiteStatus,
    merge_actor_checked,
    resolve_site_results,
)
from amane.crawlers.actor import ActorMetadata

_NAME = "山田花子"
_ORDER = ["minnano", "javdb", "av_league", "tmdb", "xslist"]
_PASSIVE = ["tmdb", "xslist"]


def _page(name: str = _NAME, birthday: str | None = None, **fields: object) -> ActorMetadata:
    return ActorMetadata.model_validate({"name": name, "birthday": birthday, **fields})


def _resolve(results: Mapping[str, ActorMetadata | None], **kwargs: object):
    return resolve_site_results(results, FilmRefs(), display_name=_NAME, order=_ORDER, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("others", "library", "expected"),
    [
        ({"minnano": "1990-01-02", "av_league": "1991-03-04"}, None, ("1990-01-02", "minnano")),
        ({"minnano": None}, None, ("1991-03-04", "tmdb")),
        ({}, None, ("1991-03-04", "tmdb")),
        ({}, "1990-01-02", (None, None)),
    ],
    ids=["不给别的站凑多数", "别的站都没写", "只有它", "库里已有"],
)
@pytest.mark.parametrize("site", ["tmdb"])
def test_birthday_only_counts_when_nobody_else_has_one(
    site: str, others: dict[str, str | None], library: str | None, expected: tuple[str | None, str | None]
) -> None:
    results: dict[str, ActorMetadata | None] = {s: _page(birthday=day, height=160) for s, day in others.items()}
    results[site] = _page(birthday="1991-03-04", overview="经历。")
    if expected[1] == "tmdb":
        expected = (expected[0], site)
    stored = {"birthday": LibraryValue(library, "minnano")} if library else None
    resolution = _resolve(results, stored=stored)
    merged = merge_actor_checked(results, resolution, profile_sites=_ORDER, image_sites=[])
    assert (merged.birthday, merged.field_sources.get("birthday")) == expected
    assert resolution.conflicts == []
    assert merged.overview == "经历。" and merged.raw[site]["birthday"] == "1991-03-04"


@pytest.mark.parametrize("passive", [True, False])
@pytest.mark.parametrize("site", _PASSIVE)
def test_it_neither_vouches_for_nor_displaces_another_page(site: str, passive: bool) -> None:
    """另一个站的页面主名只有只接受核对的站提到 (或它什么也没提): 判定与没有它时相同."""
    other = _page("別名良子", "1985-05-05")
    page = _page(aliases=["別名良子"] if passive else [], overview="经历。")
    alone, both = _resolve({"javdb": other}), _resolve({"javdb": other, site: page})
    assert both.status["javdb"] is alone.status["javdb"]
    assert both.status[site] is SiteStatus.ACCEPTED


def test_q538_xslist_birthday_votes_like_other_low_tier_sites() -> None:
    """(fork, Q538) xslist 的生日参与投票: 与另一个低可信站一致时凑成多数."""
    results = {
        "javdb": _page(birthday="1990-05-05", height=160),
        "xslist": _page(birthday="1991-03-04"),
        "av_league": _page(birthday="1991-03-04"),
    }
    merged = merge_actor_checked(results, _resolve(results), profile_sites=_ORDER, image_sites=[])
    assert merged.birthday == "1991-03-04"
