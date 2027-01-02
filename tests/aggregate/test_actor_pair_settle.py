"""(fork) 演员重名待审里程序能直接说明「不构成同一人证据」的情形 (纯函数)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_pair_settle import (
    PageList,
    PairSide,
    pages_listing_both,
    pages_sharing_id,
    profiles_apart,
    settle_pair,
)
from amane.aggregate.actor_second_evidence import Evidence2, SecondEvidence, Side
from amane.crawlers.actor import ActorMetadata
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from collections.abc import Sequence


def _side(name: str, *aliases: str, films: Sequence[str] = (), pages: Sequence[PageList] = ()) -> PairSide:
    return PairSide(name, aliases, frozenset(films), tuple(pages))


def _page(site: str, names: Sequence[str], films: Sequence[str], url: str = "") -> PageList:
    return PageList(site, frozenset(match_key(n) for n in names), frozenset(films), url)


def _evidence(
    *apart: str,
    items: Sequence[Evidence2] = (),
    main_named: Sequence[str] = (),
    snapshots: int = 0,
    split: bool = False,
    listed_apart: Sequence[str] = (),
) -> SecondEvidence:
    return SecondEvidence(
        tuple(items),
        snapshot_count=snapshots,
        apart_sites=frozenset(apart),
        main_named=tuple(main_named),
        split=split or bool(apart),
        listed_apart=tuple(listed_apart),
    )


_ALIAS = Evidence2("alias", "minnano", "互列")
_SAME_PAGE = Evidence2("site_id", "avbase", "站点 id 一致")
_BOTH = ("甲野花子", "乙川花子")


@pytest.mark.parametrize(
    ("a", "b", "evidence", "shared", "far", "settled"),
    [
        pytest.param(_side("横山夏希", "なつき"), _side("なつき"), _evidence(), (), (), "单独一个名", id="short-kana"),
        pytest.param(_side("本田もも", "MIU"), _side("MIU"), _evidence(), (), (), "单独一个名", id="latin-given-name"),
        pytest.param(
            _side("結夜"), _side("Yui"), _evidence(snapshots=1), (), (), "单独一个名", id="only-the-reading-matches"
        ),
        pytest.param(_side("結夜"), _side("Yui"), _evidence(), (), (), None, id="reading-matches-but-never-scraped"),
        pytest.param(
            _side("佐藤春希"), _side("Sato Haruki"), _evidence(snapshots=2), (), (), None, id="full-name-reading"
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"), _side("乙川花子"), _evidence(), ("乙川花子",), (), "多人共用", id="shared"
        ),
        pytest.param(
            _side("横山夏希", "なつき", "乙川花子"),
            _side("なつき", "乙川花子"),
            _evidence(),
            (),
            (),
            None,
            id="full-name-too",
        ),
        pytest.param(_side("小森あんな", "杏奈"), _side("杏奈"), _evidence(), (), (), None, id="two-kanji-alone"),
        pytest.param(
            _side("小森あんな", "杏奈"), _side("杏奈"), _evidence("javdb"), (), (), "杏奈", id="two-kanji-apart"
        ),
        pytest.param(
            _side("小森あんな", "杏奈"), _side("杏奈"), _evidence(split=True), (), (), "杏奈", id="two-kanji-split-only"
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "wikipedia", listed_apart=["minnano"]),
            (),
            (),
            "用过的名字",
            id="site-lists-the-name-and-keeps-two-pages",
        ),
        pytest.param(
            _side("小森あんな", "杏奈"),
            _side("杏奈"),
            _evidence(),
            (),
            ("臀围 82/98",),
            "杏奈",
            id="two-kanji-far-body",
        ),
        pytest.param(
            _side("横山夏希", "なつき"),
            _side("なつき"),
            _evidence(items=[_SAME_PAGE]),
            (),
            (),
            None,
            id="same-page-wins",
        ),
        pytest.param(
            _side("横山夏希", "なつき"),
            _side("なつき"),
            _evidence(main_named=["minnano"]),
            (),
            (),
            None,
            id="main-name-wins",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano"),
            (),
            ("臀围 82/98",),
            None,
            id="one-site-apart",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="two-sites-apart-only",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb", items=[_ALIAS]),
            (),
            ("臀围 82/98",),
            "身材相差很大",
            id="two-sites-and-body",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb", "wikipedia", items=[_ALIAS]),
            (),
            (),
            "各有两人各自的页面",
            id="three-sites",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["A1", "C1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            "没有 乙川花子 的片",
            id="page-lists-only-her-own-films",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["C1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="page-has-nobodys-films",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["A1", "B1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="page-has-both",
        ),
    ],
)
def test_settle_pair(
    a: PairSide,
    b: PairSide,
    evidence: SecondEvidence,
    shared: Sequence[str],
    far: Sequence[str],
    settled: str | None,
) -> None:
    for first, second in ((a, b), (b, a)):
        reason = settle_pair(first, second, evidence, shared=shared, far=far)
        assert reason is None if settled is None else reason is not None and settled in reason


@pytest.mark.parametrize(
    ("names", "films", "urls", "weak", "settled"),
    [
        pytest.param((_BOTH, ["乙川花子"]), (["A1"], ["B1"]), ("/a", "/b"), (), True, id="a-page-each"),
        pytest.param((_BOTH, ["乙川花子"]), (["A1"], ["B1"]), ("/a", "/a"), (), False, id="same-page"),
        pytest.param((_BOTH, _BOTH), (["A1"], ["B1"]), ("/a", "/b"), (), False, id="pages-list-each-other"),
        pytest.param(
            (_BOTH, ["乙川花子"]), (["A1", "B1"], ["B1"]), ("/a", "/b"), (), False, id="lists-the-others-film"
        ),
        pytest.param(
            (_BOTH, ["乙川花子"]), (["A1"], []), ("/a", "/b"), ["乙川花子"], False, id="weak-name-unproven-page"
        ),
        pytest.param(
            (_BOTH, ["乙川花子"]), (["A1"], ["B1"]), ("/a", "/b"), ["乙川花子"], True, id="weak-name-own-film"
        ),
    ],
)
def test_sougouwiki_pages_count_as_one_more_site(
    names: tuple[Sequence[str], Sequence[str]],
    films: tuple[Sequence[str], Sequence[str]],
    urls: tuple[str, str],
    weak: Sequence[str],
    settled: bool,
) -> None:
    """sougouwiki 给改过名的人只留一页: 两人各有一页时算分开两人的站点组 (与 minnano 同组)."""
    a = _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", names[0], films[0], urls[0])])
    b = _side("乙川花子", films=["B1"], pages=[_page("sougouwiki", names[1], films[1], urls[1])])
    evidence = _evidence("javdb", "javstash", items=[_ALIAS])
    for first, second in ((a, b), (b, a)):
        reason = settle_pair(first, second, evidence, weak_names=weak)
        assert (reason is not None and "sougouwiki 各有" in reason) is settled


def _meta(name: str, *aliases: str, ident: str = "", url: str = "") -> ActorMetadata:
    return ActorMetadata(
        name=name, aliases=list(aliases), provider_ids={"javdb": ident} if ident else {}, source_url=url or None
    )


_BOTH_ON_IT = _meta("丙山みお", *_BOTH, ident="Mm1")


@pytest.mark.parametrize(
    ("mine", "theirs", "adopted_by", "weak", "found"),
    [
        pytest.param(_BOTH_ON_IT, _BOTH_ON_IT, "b", (), ["javdb"], id="one-side-adopts-the-page-listing-both"),
        pytest.param(_BOTH_ON_IT, _BOTH_ON_IT, "a", (), ["javdb"], id="either-side"),
        pytest.param(_BOTH_ON_IT, _BOTH_ON_IT, "", (), [], id="nobody-adopts-it"),
        pytest.param(_BOTH_ON_IT, _meta("丙山みお", *_BOTH, ident="Mm2"), "b", (), [], id="two-pages"),
        pytest.param(
            _meta("丙山みお", *_BOTH, url="/p"), _meta("丙山みお", *_BOTH, url="/p"), "b", (), ["javdb"], id="same-url"
        ),
        pytest.param(_meta("丙山みお", "乙川花子", ident="Mm1"), _BOTH_ON_IT, "a", (), [], id="lists-one-name"),
        pytest.param(_BOTH_ON_IT, _BOTH_ON_IT, "b", ("乙川花子",), [], id="weak-name"),
    ],
)
def test_pages_listing_both(
    mine: ActorMetadata, theirs: ActorMetadata, adopted_by: str, weak: Sequence[str], found: list[str]
) -> None:
    """(fork) 两人手里是同一页、页上列着两人的展示名、一方采用着: 站点把两人列在同一页."""
    a = Side("甲野花子", {"javdb": mine} if adopted_by == "a" else {})
    b = Side("乙川花子", {"javdb": theirs} if adopted_by == "b" else {})
    assert pages_listing_both(a, b, ({"javdb": mine}, {"javdb": theirs}), weak_names=weak) == found
    assert pages_listing_both(a, b, ({}, {"javdb": theirs}), weak_names=weak) == []  # 一方手里没有 (或判定不是她)


def test_a_page_listing_both_keeps_the_pair_open() -> None:
    """三个站点组各立一页也定不下来: 有站把两人列在同一页."""
    a, b = _side("甲野花子", "乙川花子"), _side("乙川花子")
    evidence = _evidence("minnano", "javdb", "wikipedia", items=[_ALIAS])
    assert settle_pair(a, b, evidence) is not None
    assert settle_pair(a, b, evidence, same_page=["javdb"]) is None


def test_q328_two_actors_holding_the_same_site_id_are_found() -> None:
    """(fork, Q328) 两人给着同一个站点编号 (一方那页只是挂起、没采用也算)."""
    page = ActorMetadata(name="ひなた", provider_ids={"javdb": "AbCdE"})
    other = ActorMetadata(name="月島こあ", provider_ids={"javdb": "AbCdE"})
    shared = pages_sharing_id(({"javdb": page}, {"javdb": other}))
    assert shared == ["javdb"]


def test_q328_different_or_url_only_pages_are_not_a_shared_id() -> None:
    one = {"javdb": ActorMetadata(name="a", provider_ids={"javdb": "AbCdE"}), "sougouwiki": ActorMetadata(name="a")}
    two = {"javdb": ActorMetadata(name="b", provider_ids={"javdb": "FgHiJ"}), "sougouwiki": ActorMetadata(name="b")}
    assert pages_sharing_id((one, two)) == []


def _profile_pages(birthday: str, height: int, sites: tuple[str, ...]) -> dict[str, ActorMetadata]:
    return {site: ActorMetadata(name="x", birthday=birthday, height=height) for site in sites}


def test_q569_profiles_agreed_by_many_sites_that_differ_are_two_people() -> None:
    """(fork, Q569, 1991 椎名ゆきの / 椎菜える 形态) 两边各有三个以上独立站点组写同一个完整生日、年份差得开、身高也不同: 两个人."""
    sites = ("minnano", "javstash", "av_league")
    a = _profile_pages("2001-11-08", 155, sites)
    assert profiles_apart((a, _profile_pages("1998-06-30", 161, sites))) is not None
    assert profiles_apart((a, _profile_pages("1998-06-30", 155, sites))) is None  # 身高一致
    assert profiles_apart((a, _profile_pages("2000-11-08", 161, sites))) is None  # 只差一年 (虚报常见)
    assert profiles_apart((a, _profile_pages("1998-06-30", 161, sites[:2]))) is None  # 站不够
    mixed = {**_profile_pages("1998-06-30", 161, sites), **_profile_pages("2001-11-08", 155, ("avbase",))}
    assert profiles_apart((a, mixed)) is None  # 一边自己都不一致
