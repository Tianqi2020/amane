"""(fork) 只接受核对的站 (``PASSIVE_SITES``: tmdb, xslist): 不替别的页面作证; tmdb 不左右生日, xslist 的生日先往后挪一天再投票 (Q538)."""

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
from amane.aggregate.birthday_precision import PlaceholderTable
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


@pytest.mark.parametrize(
    ("xslist", "others", "expected"),
    [
        ("1991-03-03", {"javdb": "1990-05-05", "av_league": "1991-03-04"}, ("1991-03-04", "av_league")),
        ("1991-03-03", {}, ("1991-03-04", "xslist")),
        ("1991", {}, ("1991-00-00", "xslist")),
        ("1991-03-03", {"javdb": "1991-03-04"}, ("1991-03-04", "javdb")),
    ],
    ids=["挪后与别的站凑成多数", "只有它也挪", "只到年份不挪", "挪后不再挪第二次"],
)
def test_q538_xslist_birthday_is_shifted_one_day_before_the_vote(
    xslist: str, others: dict[str, str], expected: tuple[str, str]
) -> None:
    """(fork, Q538, 用户 12-31 批准「先往后挪一天再算」) xslist 的完整日期进计票前就往后挪一天, 以挪后的值计票; 计票后不再替它挪."""
    results = {site: _page(birthday=day, height=160) for site, day in others.items()}
    results["xslist"] = _page(birthday=xslist)
    resolution = _resolve(results)
    merged = merge_actor_checked(results, resolution, profile_sites=_ORDER, image_sites=[])
    assert (merged.birthday, merged.field_sources.get("birthday")) == expected
    assert merged.raw["xslist"]["birthday"] == results["xslist"].birthday  # 快照照存原值


_TABLE = PlaceholderTable(
    month_days={
        "minnano": frozenset({"11-30"}),
        "javdatabase": frozenset({"11-30"}),
        "xslist": frozenset({"07-06"}),  # 各站的占位表按页面原值统计
    }
)


@pytest.mark.parametrize(
    ("xslist", "others", "placeholders", "expected"),
    [
        pytest.param(
            "1985-11-29",
            {"minnano": "1985-11-30", "javdatabase": "1985-11-30"},
            _TABLE,
            "1985-00-00",
            id="别站占位的前一天",
        ),
        pytest.param("1990-07-06", {"javdb": "1990"}, _TABLE, "1990-00-00", id="它自己的占位写法"),
        pytest.param("1990-12-31", {"javdb": "1991-01-01"}, None, "1991-00-00", id="别站单独写的1月1日的前一天"),
        pytest.param("1990-12-31", {}, None, "1991-00-00", id="挪后是只有它写的1月1日"),
        pytest.param("1990-07-05", {"javdb": "1990"}, _TABLE, "1990-07-06", id="挪后撞上它自己的占位写法仍是确切日期"),
        pytest.param("1985-11-28", {"minnano": "1985-11-30"}, _TABLE, "1985-11-29", id="不在占位前一天的照挪"),
    ],
)
def test_q538_the_shift_never_turns_a_placeholder_into_an_exact_date(
    xslist: str, others: dict[str, str], placeholders: PlaceholderTable | None, expected: str
) -> None:
    """(fork, Q538 第四轮) 占位写法 (各站的占位表、别站占位日期的前一天、单一来源的 1 月 1 日) 按页面原值判过才挪: 挪过的月日不再查占位表."""
    results = {site: _page(birthday=day) for site, day in others.items()}
    results["xslist"] = _page(birthday=xslist)
    order = [*_ORDER, "javdatabase"]
    resolution = resolve_site_results(results, FilmRefs(), display_name=_NAME, order=order, placeholders=placeholders)  # type: ignore[arg-type]
    merged = merge_actor_checked(results, resolution, profile_sites=order, image_sites=[])
    assert merged.birthday == expected
    assert merged.raw["xslist"]["birthday"] == xslist  # 快照照存原值


def test_q538_xslist_birthday_decides_between_two_other_pages() -> None:
    """(fork, Q538) 两家各执一词时 xslist (挪一天后) 的一票算数."""
    results = {
        "javdb": _page(birthday="1990-05-05", height=160),
        "minnano": _page(birthday="1992-07-08", height=160),
        "xslist": _page(birthday="1992-07-07"),
    }
    merged = merge_actor_checked(results, _resolve(results), profile_sites=_ORDER, image_sites=[])
    assert merged.birthday == "1992-07-08"
