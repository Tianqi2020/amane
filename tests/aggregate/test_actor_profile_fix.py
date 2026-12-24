"""(fork) 演员资料项的改正、生日反证的作品重合、差一字查重."""

from datetime import date

import pytest

from amane.aggregate.actor_dup import one_char_candidates
from amane.aggregate.actor_identity import SiteStatus, build_film_refs, resolve_site_results
from amane.aggregate.actor_profile_fix import sane_profile, unfit_value
from amane.aggregate.official_cast import FilmOfficialView
from amane.crawlers.actor import ActorMetadata
from amane.handlers.actor_official_name import official_spelling
from tests.aggregate.test_actor_dup import _a

ORDER = ["minnano", "avbase", "javdb"]


def test_all_small_measurements_are_inches() -> None:
    fixed = sane_profile(ActorMetadata(name="甲", bust=34, waist=23, hip=35))
    assert (fixed.bust, fixed.waist, fixed.hip) == (86, 58, 89)


def test_one_odd_measurement_is_dropped_and_normal_ones_stay() -> None:
    fixed = sane_profile(ActorMetadata(name="甲", bust=88, waist=24, hip=89))
    assert (fixed.bust, fixed.waist, fixed.hip) == (88, None, 89)


@pytest.mark.parametrize(
    ("text", "kept"),
    [("東京都", True), ("架空の国 (具体的な出身地は不明)", False), ("どこかの町で育ちました。", False)],
)
def test_birthplace_must_be_a_place(text: str, kept: bool) -> None:
    assert (sane_profile(ActorMetadata(name="甲", birthplace=text)).birthplace == text) is kept
    assert unfit_value("birthplace", text) is not kept


@pytest.mark.parametrize(
    ("page_name", "films", "status"),
    [
        ("別野花子", ["BBB-001", "BBB-002", "BBB-003"], SiteStatus.ACCEPTED),
        ("別野花子", ["CCC-001"], SiteStatus.FOREIGN),
        ("別野花子（熟女）", ["BBB-001", "BBB-002", "BBB-003"], SiteStatus.FOREIGN),
    ],
)
def test_shared_works_outweigh_a_birthday_gap(page_name: str, films: list[str], status: SiteStatus) -> None:
    """生日差很多的页面: 和核对通过的页面作品重合够多就不判别人; 站点带区分后缀又不沾库里影片的除外."""
    library = build_film_refs((n, [], "2020-01-01") for n in ["AAA-001", "AAA-002"])
    shared = ["BBB-001", "BBB-002", "BBB-003"]
    pages = {
        "minnano": ActorMetadata(name="甲野舞", birthday="1999-01-02", film_numbers=["AAA-001", *shared]),
        "avbase": ActorMetadata(name="甲野舞", birthday="1999-01-02", film_numbers=["AAA-002", *shared]),
        "javdb": ActorMetadata(name=page_name, birthday="1980-05-05", film_numbers=films, aliases=["甲野舞"]),
    }
    res = resolve_site_results(pages, library, display_name="甲野舞", order=ORDER)
    assert res.status["javdb"] is status


def test_one_character_apart_needs_corroboration() -> None:
    body = {"height": 160, "bust": 88, "waist": 58, "hip": 90}
    born = date(1998, 1, 2).isoformat()
    same = [_a(1, "架空ひまり", body=body, birthday=born), _a(2, "架空ひかり", body=body, birthday=born)]
    assert set(one_char_candidates(same)) == {(1, 2)}
    assert not one_char_candidates([_a(1, "架空ひまり"), _a(2, "架空ひかり")])


@pytest.mark.parametrize(
    ("current", "credits", "expected"),
    [
        ("架空內子", ["架空内子"], "架空内子"),
        ("Kako", ["KAKO"], "KAKO"),
        ("架空内子", ["架空内子"], None),
        ("架空內子", ["別の人"], None),
        ("架空內子", ["架空内子", "架空內子"], None),
    ],
)
def test_official_glyphs_win(current: str, credits: list[str], expected: str | None) -> None:
    views = [FilmOfficialView(f"AAA-{i:03d}", ((name, None),)) for i, name in enumerate(credits)]
    found = official_spelling(current, views)
    assert (found.name if found else None) == expected
