"""(fork) 名字与展示名的「联系」: 不够又有反证时页面不用、名字不写进别名; 够了照用. 名字全是编的."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_identity import FilmRefs, SiteStatus, identity_key, resolve_site_results
from amane.crawlers.actor import ActorMetadata

_DISPLAY, _OTHER = "甲野花子", "乙野桃子"


def _resolve(pages: dict[str, ActorMetadata], refs: FilmRefs):
    return resolve_site_results(pages, refs, display_name=_DISPLAY, order=list(pages))


def _page(name: str, *aliases: str) -> ActorMetadata:
    return ActorMetadata(name=name, aliases=list(aliases), film_numbers=["AAA-001"])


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
    """两组互列: 作品表零重合的页面凭影片侧候选照用 (旧 NFO 里才只剩这一格的那种)."""
    refs = FilmRefs(frozenset({"zzz001"}), cast_candidates=((identity_key(_OTHER), ("ZZZ-001",)),))
    resolution = _resolve({"javdb": _page(_OTHER, _DISPLAY), "avbase": _page(_DISPLAY, _OTHER)}, refs)

    assert resolution.assessments["javdb"].detail["cast_name"] == _OTHER


def test_page_headed_by_the_display_name_only_loses_the_doubted_alias() -> None:
    """主名是展示名、只在别名里列着存疑名字的页面照用, 只是那个名字不写进别名."""
    resolution = _resolve({"minnano": _page(_DISPLAY, _OTHER)}, _APART)

    assert "minnano" in resolution.kept
    assert resolution.borrowed_names == (_OTHER,)


@pytest.mark.parametrize(
    ("site", "main", "aliases", "reading", "kept"),
    [
        pytest.param("stashdb", "Miku Kouno", ["甲野みく", "旧名さくら"], "こうのみく", True, id="全名读音对得上"),
        pytest.param("stashdb", "Miku Kouno", ["旧名さくら"], "こうのみく", False, id="只凭读音"),
        pytest.param("stashdb", "Miku Kouno", ["甲野みく", "旧名さくら"], None, False, id="姓的读音没处核对"),
        pytest.param("stashdb", "Miku Otsuka", ["甲野みく", "旧名さくら"], "こうのみく", False, id="姓对不上"),
        pytest.param(
            "javdatabase", "Miku Kouno", ["甲野みく", "旧名さくら"], "こうのみく", False, id="按罗马字归页的站"
        ),
    ],
)
def test_romaji_main_name_reading_the_display_name(
    site: str, main: str, aliases: list[str], reading: str | None, kept: bool
) -> None:
    """(fork) 罗马字主名是展示名全名的读音、别名又写着展示名: 主名算她. 别的页面已经锚定时, 不靠这条的页面不用."""
    anchor = ActorMetadata(name="甲野みく", aliases=[reading] if reading else [], height=160)
    pages = {"minnano": anchor, site: ActorMetadata(name=main, aliases=aliases)}
    resolution = resolve_site_results(pages, FilmRefs(), display_name="甲野みく", order=list(pages))

    assert (site in resolution.kept) is kept
