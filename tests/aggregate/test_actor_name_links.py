"""(fork) 名字与展示名的「联系」: 不够又有反证时页面不用、名字不写进别名; 够了照用. 名字全是编的."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_identity import FilmRefs, SiteStatus, identity_key, resolve_site_results
from amane.aggregate.actor_identity_rules import IdentityRules
from amane.config.manager import ActorScrapingConfig
from amane.crawlers.actor import ActorMetadata

_DISPLAY, _OTHER = "甲野花子", "乙野桃子"


def _resolve(pages: dict[str, ActorMetadata], refs: FilmRefs):
    return resolve_site_results(pages, refs, display_name=_DISPLAY, order=list(pages))


def _page(name: str, *aliases: str) -> ActorMetadata:
    return ActorMetadata(name=name, aliases=list(aliases), film_numbers=["AAA-001"])


def _bare(name: str, *aliases: str) -> ActorMetadata:
    """没有作品列表的页面 (零重合的页不走名字联系)."""
    return ActorMetadata(name=name, aliases=list(aliases))


_APART = FilmRefs(frozenset({"aaa001"}), together_names=frozenset({identity_key(_OTHER)}))


def test_single_linked_name_listed_apart_is_not_used() -> None:
    pages = {"javdb": _page(_OTHER, _DISPLAY), "wikipedia": _page(_OTHER), "minnano": _page(_DISPLAY)}
    # 主名是那个名字的两页不用; 主名是展示名的照用
    resolution = _resolve(pages, _APART)

    assert resolution.status["javdb"] is SiteStatus.UNUSED and resolution.status["wikipedia"] is SiteStatus.UNUSED
    assert "minnano" in resolution.kept
    assert resolution.borrowed_names == (_OTHER,)


@pytest.mark.parametrize(
    ("pages", "refs"),
    [
        pytest.param({"javdb": _page(_OTHER, _DISPLAY)}, FilmRefs(frozenset({"aaa001"})), id="没有反证"),
        pytest.param({"javdb": _page(_OTHER, _DISPLAY), "avbase": _page(_DISPLAY, _OTHER)}, _APART, id="两组互列"),
        pytest.param(
            {"javdb": _page(_OTHER, _DISPLAY)},
            FilmRefs(
                frozenset({"aaa001"}),
                together_names=_APART.together_names,
                official_names=_APART.together_names,
            ),
            id="一处互列加官方署名",
        ),
    ],
)
def test_names_are_left_alone(pages: dict[str, ActorMetadata], refs: FilmRefs) -> None:
    resolution = _resolve(pages, refs)

    assert "javdb" in resolution.kept
    assert resolution.borrowed_names == ()


def test_linked_name_counts_the_film_side_candidates() -> None:
    """两组互列: 没有作品列表的页面凭影片侧候选照用."""
    refs = FilmRefs(frozenset({"zzz001"}), cast_candidates=((identity_key(_OTHER), ("ZZZ-001",)),))
    resolution = _resolve({"javdb": _bare(_OTHER, _DISPLAY), "avbase": _bare(_DISPLAY, _OTHER)}, refs)

    assert resolution.assessments["javdb"].detail["cast_name"] == _OTHER


def test_pages_with_zero_overlap_do_not_use_name_links() -> None:
    """(fork) 作品表与库里影片零重合的页: 不算联系来源, 也不凭联系认影片侧候选."""
    refs = FilmRefs(frozenset({"zzz001"}), cast_candidates=((identity_key(_OTHER), ("ZZZ-001",)),))
    resolution = _resolve({"javdb": _page(_OTHER, _DISPLAY), "avbase": _page(_DISPLAY, _OTHER)}, refs)

    assert "cast_name" not in resolution.assessments["javdb"].detail


def test_generic_display_name_has_no_name_links() -> None:
    """(fork) 展示名是通用名时名字联系不算: 主名另一个、别名里有展示名、作品零重合的页不采用."""
    other = identity_key(_OTHER)
    refs = FilmRefs(frozenset({"zzz001"}), cast_candidates=((other, ("ZZZ-001",)),))
    pages = {"javdb": _page(_OTHER, "ひかり"), "minnano": _page(_OTHER, "ひかり")}
    resolution = resolve_site_results(pages, refs, display_name="ひかり", order=list(pages))

    assert not resolution.kept


@pytest.mark.parametrize(
    ("together", "proven"),
    [(frozenset(), True), (frozenset({identity_key(_OTHER)}), False)],
    ids=["写在本片名单里", "名单里并列过两人"],
)
def test_linked_headline_in_the_film_cast_proves_the_page(together: frozenset[str], proven: bool) -> None:
    """页面列着展示名, 主名与展示名联系够又写在本片网上名单里 (名单里没认出的名字不止一个也算)."""
    refs = FilmRefs(frozenset({"zzz001"}), cast_listed=((identity_key(_OTHER), ("ZZZ-001",)),), together_names=together)
    resolution = _resolve({"javdb": _bare(_OTHER, _DISPLAY), "avbase": _bare(_OTHER, _DISPLAY)}, refs)

    assert (resolution.assessments["javdb"].detail.get("cast_name") == _OTHER) is proven


@pytest.mark.parametrize(("need", "proven"), [(2, True), (3, False)])
def test_name_link_min_setting(need: int, proven: bool) -> None:
    refs = FilmRefs(frozenset({"zzz001"}), cast_candidates=((identity_key(_OTHER), ("ZZZ-001",)),))
    pages = {"javdb": _bare(_OTHER, _DISPLAY), "avbase": _bare(_DISPLAY, _OTHER)}
    rules = IdentityRules.from_config(ActorScrapingConfig(identity_name_link_min=need))
    resolution = resolve_site_results(pages, refs, display_name=_DISPLAY, order=list(pages), rules=rules)

    assert ("cast_name" in resolution.assessments["javdb"].detail) is proven


def test_page_headed_by_the_display_name_only_loses_the_doubted_alias() -> None:
    """主名是展示名、只在别名里列着存疑名字的页面照用, 只是那个名字不写进别名."""
    resolution = _resolve({"minnano": _page(_DISPLAY, _OTHER)}, _APART)

    assert "minnano" in resolution.kept
    assert resolution.borrowed_names == (_OTHER,)


def test_names_on_a_page_the_user_adopted_are_not_withdrawn() -> None:
    pages = {"javdb": _page(_OTHER, _DISPLAY), "minnano": _page(_DISPLAY, _OTHER)}
    pages["wikipedia"] = _page(_OTHER)
    assert _resolve({"minnano": pages["minnano"]}, _APART).borrowed_names == (_OTHER,)
    resolution = resolve_site_results(
        {"minnano": pages["minnano"]}, _APART, display_name=_DISPLAY, order=["minnano"], adopted_sites={"minnano"}
    )
    assert resolution.borrowed_names == ()


def test_romaji_main_name_alone_does_not_adopt_the_page() -> None:
    """(fork) 罗马字主名读作展示名、别名里写着展示名, 别的页面也给出同一读音: 只凭这些不采用 (展示名只出现在别名里)."""
    pages = {
        "minnano": ActorMetadata(name="甲野みく", aliases=["こうのみく"], height=160),
        "stashdb": ActorMetadata(name="Miku Kouno", aliases=["甲野みく", "旧名さくら"]),
    }
    resolution = resolve_site_results(pages, FilmRefs(), display_name="甲野みく", order=list(pages))

    assert "minnano" in resolution.kept
    assert "stashdb" not in resolution.kept
