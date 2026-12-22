"""(fork) 只接受核对的站 (``PASSIVE_SITES``: tmdb): 不替别的页面作证, 不左右生日."""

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
_ORDER = ["minnano", "javdb", "av_league", "tmdb"]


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
def test_birthday_only_counts_when_nobody_else_has_one(
    others: dict[str, str | None], library: str | None, expected: tuple[str | None, str | None]
) -> None:
    results: dict[str, ActorMetadata | None] = {site: _page(birthday=day, height=160) for site, day in others.items()}
    results["tmdb"] = _page(birthday="1991-03-04", overview="经历。")
    stored = {"birthday": LibraryValue(library, "minnano")} if library else None
    resolution = _resolve(results, stored=stored)
    merged = merge_actor_checked(results, resolution, profile_sites=_ORDER, image_sites=[])
    assert (merged.birthday, merged.field_sources.get("birthday")) == expected
    assert resolution.conflicts == []
    assert merged.overview == "经历。" and merged.raw["tmdb"]["birthday"] == "1991-03-04"


@pytest.mark.parametrize("passive", [True, False])
def test_it_neither_vouches_for_nor_displaces_another_page(passive: bool) -> None:
    """另一个站的页面主名只有 tmdb 提到 (或 tmdb 什么也没提): 判定与没有 tmdb 时相同."""
    other = _page("別名良子", "1985-05-05")
    tmdb = _page(aliases=["別名良子"] if passive else [], overview="经历。")
    alone, both = _resolve({"javdb": other}), _resolve({"javdb": other, "tmdb": tmdb})
    assert both.status["javdb"] is alone.status["javdb"]
    assert both.status["tmdb"] is SiteStatus.ACCEPTED
