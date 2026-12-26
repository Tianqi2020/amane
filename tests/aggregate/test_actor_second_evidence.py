"""分类重名的第二条独立证据 (纯函数): 页面互认 / 站点 id 一致 / 作品表署名, 以及反证与不可信快照."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_second_evidence import Side, find_second_evidence, fold_all, trusted_snapshots
from amane.crawlers.actor import ActorMetadata


def _meta(name: str, aliases: list[str] | None = None, *, ids: dict[str, str] | None = None, films=()) -> ActorMetadata:
    return ActorMetadata(name=name, aliases=aliases or [], provider_ids=ids or {}, film_numbers=list(films))


def _side(name: str, snaps: dict[str, ActorMetadata], films=(), confirmed=()) -> Side:
    return Side(name, snaps, fold_all(films), frozenset(confirmed))


def test_page_listing_both_names_is_evidence() -> None:
    page = _meta("甲", ["乙"])
    ev = find_second_evidence(_side("甲", {"minnano": page}), _side("乙", {}))
    assert ev.ok and ev.groups == {"minnano"} and [e.kind for e in ev.items] == ["alias"]


def test_page_with_only_one_name_is_not_evidence() -> None:
    """页面只有对方的名字、没有自己的 (搜索误中的页面): 不算名字互认."""
    ev = find_second_evidence(_side("甲", {"minnano": _meta("乙")}), _side("乙", {}))
    assert not ev.ok and not ev.items


def test_same_site_id_is_evidence_only_when_page_is_each_side() -> None:
    a = _meta("丙", ids={"minnano": "https://www.minnano-av.com/actress12.html"})
    b = _meta("丁", ids={"minnano": "https://www.minnano-av.com/actress12.html"})
    # 页面都不是各自的 (没有作品重合、页面也没列自己的名字): 不算
    assert not find_second_evidence(_side("甲", {"minnano": a}), _side("乙", {"minnano": b})).ok
    ev = find_second_evidence(
        _side("甲", {"minnano": a}, confirmed=["minnano"]), _side("乙", {"minnano": b}, confirmed=["minnano"])
    )
    assert ev.ok and [e.kind for e in ev.items] == ["site_id"]


def test_different_site_id_is_contradiction_even_with_other_evidence() -> None:
    a = _meta("甲", ["乙"], ids={"javdb": "AAA"})
    b = _meta("乙", ["甲"], ids={"javdb": "BBB"})
    ev = find_second_evidence(_side("甲", {"minnano": _meta("甲", ["乙"]), "javdb": a}), _side("乙", {"javdb": b}))
    assert ev.items and ev.contradictions and not ev.ok


@pytest.mark.parametrize(
    ("current_name", "javstash_names", "apart", "far", "ok"),
    [
        pytest.param("乙", ["甲", "乙"], ("minnano", "javdb"), (), True, id="renamed-page-and-another-site"),
        pytest.param("乙", ["甲"], ("minnano",), (), False, id="renamed-page-alone"),
        pytest.param("乙", ["甲", "乙"], ("minnano",), ("臀围 82/98",), False, id="renamed-page-but-far-body"),
        pytest.param(None, ["甲", "乙"], ("minnano",), (), True, id="page-lists-both-names-one-site-apart"),
        pytest.param(None, ["甲", "乙"], ("minnano", "javdb"), (), False, id="page-lists-both-names-two-sites-apart"),
    ],
)
def test_shared_page_overrides_separate_pages_elsewhere(
    current_name: str | None, javstash_names: list[str], apart: tuple[str, ...], far: tuple[str, ...], ok: bool
) -> None:
    """(fork) 两人采信同一页、那一页写明甲改名乙 (或列着两个名字而只有一个站组把两人分开), 又有别的站作证: 别的站各有一页当成每个艺名各立一页, 不算反证."""
    page = ActorMetadata(name="甲", current_name=current_name, aliases=["乙"], provider_ids={"avbase": "9"})
    ev = find_second_evidence(
        _side(
            "甲",
            {
                "avbase": page,
                "javstash": _meta("甲", javstash_names),
                **{site: _meta("甲", ids={site: "1"}) for site in apart},
            },
        ),
        _side("乙", {"avbase": page, **{site: _meta("乙", ids={site: "2"}) for site in apart}}),
        far=far,
    )
    assert ev.ok is ok and ev.strong is ok and ev.apart_sites == set(apart)
    assert ("每个艺名各立一页" in ev.id_note and "每个艺名各立一页" in ev.summary()) is ok
    assert bool(ev.contradictions) is not ok


@pytest.mark.parametrize(
    ("apart", "close", "ok"),
    [
        pytest.param(("minnano",), ("身高 170/170", "胸围 87/88", "腰围 60/58"), True, id="one-site-apart-close-body"),
        pytest.param(("minnano",), ("身高 170/170", "胸围 87/88"), False, id="too-few-fields"),
        pytest.param(("minnano", "javdb"), ("身高 170/170", "胸围 87/88", "腰围 60/58"), False, id="two-sites-apart"),
    ],
)
def test_close_body_overrides_one_site_with_separate_pages(
    apart: tuple[str, ...], close: tuple[str, ...], ok: bool
) -> None:
    """(fork) 两个独立站点组互列两个名字, 只有一个站给两人各立一页, 身高三围又相近: 当成每个艺名各立一页."""
    both = {"avbase": _meta("甲", ["乙"]), "javstash": _meta("甲", ["乙"])}
    ev = find_second_evidence(
        _side("甲", {**both, **{site: _meta("甲", ids={site: "1"}) for site in apart}}),
        _side("乙", {site: _meta("乙", ids={site: "2"}) for site in apart}),
        close=close,
    )
    assert ev.ok is ok and ("身材相近" in ev.id_note) is ok


@pytest.mark.parametrize("site", ["javstash", "minnano"])
def test_alias_on_a_site_with_both_pages_is_only_a_used_name(site: str) -> None:
    """(fork) 站给两人各立一页, 又在甲的页面列着乙: 用过同一个名字, 不是互列."""
    ev = find_second_evidence(
        _side("甲", {site: _meta("甲", ["乙"], ids={site: "1"})}), _side("乙", {site: _meta("乙", ids={site: "2"})})
    )
    assert not ev.items and not ev.main_named
    assert ev.split and ev.apart_sites == {site} and ev.listed_apart == (site,)


@pytest.mark.parametrize(
    ("site", "names", "listed", "kinds"),
    [
        pytest.param("javdb", ["甲"], ["B-1"], ["films"], id="page-credits-her-with-the-others-film"),
        pytest.param("javdb", ["甲", "乙"], ["B-1"], ["alias"], id="the-others-page-with-both-names"),
        pytest.param("javdb", ["甲", "乙"], ["A-1", "B-1"], ["alias", "films"], id="page-with-films-of-both"),
        pytest.param("javdatabase", ["甲"], ["A-1", "B-1"], [], id="page-keyed-by-the-romaji"),
    ],
)
def test_which_page_filmography_counts(site: str, names: list[str], listed: list[str], kinds: list[str]) -> None:
    page = _meta(names[0], names[1:], films=listed)
    ev = find_second_evidence(_side("甲", {site: page}, ["A-1"]), _side("乙", {}, ["B-1"]))
    assert [e.kind for e in ev.items] == kinds


@pytest.mark.parametrize(
    ("latin", "explicit", "groups"),
    [
        pytest.param("Raira Kano", True, {"javstash", "wikipedia"}, id="given-name-matches"),
        pytest.param("Marin Hoshimi", True, {"wikipedia"}, id="another-name"),
        pytest.param("Raira Kano", False, set(), id="romaji-alone-is-not-evidence"),
    ],
)
def test_romaji_of_the_other_name_backs_up_an_explicit_listing(latin: str, explicit: bool, groups: set[str]) -> None:
    pages = {"javstash": _meta("櫻茉日", [latin]), "avbase": _meta("櫻茉日", ["叶ライラ"] if explicit else [])}
    assert find_second_evidence(_side("櫻茉日", pages), _side("叶ライラ", {})).groups == groups


def test_weak_name_site_pages_do_not_count_as_apart() -> None:
    """(fork) 弱名一方按名字搜到的页面说明不了什么: 只有作品核对过的站才算把两人分开; 弱名作页面主名也不算."""
    a, b = _meta("はるか", ids={"javdb": "A"}), _meta("初美沙希", ids={"javdb": "B"})
    loose = find_second_evidence(_side("はるか", {"javdb": a}), _side("初美沙希", {"javdb": b}), weak_names=["はるか"])
    assert loose.contradictions and not loose.apart_sites
    checked = find_second_evidence(
        _side("はるか", {"javdb": a}, confirmed=["javdb"]), _side("初美沙希", {"javdb": b}), weak_names=["はるか"]
    )
    assert checked.apart_sites == {"javdb"}
    named = find_second_evidence(_side("初美沙希", {"minnano": a}), _side("はるか", {}), weak_names=["はるか"])
    assert named.main_named == ()
    assert find_second_evidence(_side("はるか", {"minnano": b}), _side("初美沙希", {})).main_named == ("minnano",)


def test_javdatabase_slug_is_not_an_id() -> None:
    """javdatabase 的 id 是按名字生成的, 同一个人的两个艺名不同, 不算反证."""
    a = _meta("甲", ["乙"], ids={"javdatabase": "kou"})
    b = _meta("乙", ["甲"], ids={"javdatabase": "otsu"})
    ev = find_second_evidence(_side("甲", {"javdatabase": a}), _side("乙", {"javdatabase": b}))
    assert ev.ok and not ev.contradictions


def test_film_list_naming_other_sides_solo_film() -> None:
    page = _meta("甲", films=["AAA-001", "BBB-002"])
    owner = _side("甲", {"javdb": page}, films=["AAA-001"], confirmed=["javdb"])
    ev = find_second_evidence(owner, _side("乙", {}, films=["BBB-002"]))
    assert ev.ok and [e.kind for e in ev.items] == ["films"]
    # 对方的这部片也挂在自己名下 (共演): 不是独有的, 不算
    assert not find_second_evidence(owner, _side("乙", {}, films=["AAA-001"])).ok


def test_weak_names_block_alias_evidence() -> None:
    page = _meta("はるか", ["初美沙希"])
    ev = find_second_evidence(_side("はるか", {"minnano": page}), _side("初美沙希", {}), weak_names=["はるか"])
    assert not ev.items


def test_avbase_and_wikipedia_count_as_one_group() -> None:
    page = _meta("甲", ["乙"])
    ev = find_second_evidence(_side("甲", {"avbase": page, "wikipedia": page}), _side("乙", {}))
    assert len(ev.items) == 2 and ev.groups == {"wikipedia"}


def test_trusted_snapshots_filters_untrusted_missing_and_excluded_sites() -> None:
    raw = {
        "minnano": _meta("甲").model_dump(),
        "javdb": _meta("甲").model_dump(),
        "avbase": _meta("甲").model_dump(),
        "sougouwiki": _meta("甲").model_dump(),
        "gfriends": _meta("甲").model_dump(),
        "wikipedia": "坏数据",
    }
    statuses = {
        "minnano": "accepted",
        "javdb": "held",
        "sougouwiki": "accepted",
        "gfriends": "accepted",
        "wikipedia": "accepted",
    }
    assert set(trusted_snapshots(raw, statuses)) == {"minnano"}  # javdb 不可信, avbase 无记录, 其余被排除或写坏


def test_gender_difference_is_contradiction() -> None:
    page = _meta("甲", ["乙"])
    male = Side("乙", {}, frozenset(), frozenset(), "male")
    female = Side("甲", {"minnano": page}, frozenset(), frozenset(), "female")
    ev = find_second_evidence(female, male)
    assert ev.items and not ev.ok and "性别不同" in ev.contradictions[0]
    # 一方未知不算反证
    assert find_second_evidence(female, Side("乙", {}, gender="unknown")).ok


def test_cast_list_listing_both_apart_is_contradiction() -> None:
    page = _meta("甲", ["乙"])
    ev = find_second_evidence(_side("甲", {"minnano": page}), _side("乙", {}), apart=["AAA-001"])
    assert ev.items and not ev.ok and "分开列" in ev.contradictions[0]


def test_weak_name_side_needs_film_overlap_for_site_id() -> None:
    """弱名 (YURI 这类不含汉字假名): 站点 id 一致也只在该站有作品重合时才算, 页面上列着名字不够."""
    a = _meta("YURI", ["上園ゆりか"], ids={"avbase": "4826"})
    b = _meta("上園ゆりか", ids={"avbase": "4826"})
    weak = ["YURI"]
    assert not find_second_evidence(
        _side("YURI", {"avbase": a}), _side("上園ゆりか", {"avbase": b}), weak_names=weak
    ).ok
    ok = find_second_evidence(
        _side("YURI", {"avbase": a}, confirmed=["avbase"]),
        _side("上園ゆりか", {"avbase": b}, confirmed=["avbase"]),
        weak_names=weak,
    )
    assert ok.ok and [e.kind for e in ok.items] == ["site_id"]


def test_multi_cast_films_are_not_film_evidence() -> None:
    page = _meta("甲", films=["AAA-001", "BBB-002"])
    owner = _side("甲", {"javdb": page}, films=["AAA-001"], confirmed=["javdb"])
    other = _side("乙", {}, films=["BBB-002"])
    assert find_second_evidence(owner, other).ok
    assert not find_second_evidence(owner, other, multi_cast=["BBB-002"]).ok


def test_cast_list_apart_is_overridden_by_two_alias_groups() -> None:
    """名单分列是软反证: 两个独立站点组的页面都互列两名就推翻 (站点常把新旧艺名都列进名单), 只有一站则仍是反证."""
    page = _meta("甲", ["乙"])
    one = find_second_evidence(_side("甲", {"minnano": page}), _side("乙", {}), apart=["AAA-001"])
    assert not one.ok and "分开列" in one.contradictions[0]
    two = find_second_evidence(_side("甲", {"minnano": page, "javdb": page}), _side("乙", {}), apart=["AAA-001"])
    assert two.ok and "被 2 站别名推翻" in two.note and not two.contradictions
    # avbase 与 wikipedia 同组, 只算一站
    same = find_second_evidence(_side("甲", {"avbase": page, "wikipedia": page}), _side("乙", {}), apart=["AAA-001"])
    assert not same.ok


def test_gender_and_site_id_stay_hard_even_when_apart_is_overridden() -> None:
    page = _meta("甲", ["乙"], ids={"minnano": "actress1"})
    other = _meta("乙", ["甲"], ids={"minnano": "actress2"})
    ev = find_second_evidence(
        _side("甲", {"minnano": page, "javdb": page}), _side("乙", {"minnano": other}), apart=["AAA-001"]
    )
    assert not ev.ok and any("站点 id 不同" in c for c in ev.contradictions)


def test_cast_list_apart_by_two_sources_is_hard_even_with_two_alias_groups() -> None:
    """软反证的护栏: 只有一个来源把两人分开列才允许被推翻; >=2 个来源都分开列 (apart_hard) 别名互列也推翻不了."""
    page = _meta("甲", ["乙"])
    sides = (_side("甲", {"minnano": page, "javdb": page}), _side("乙", {}))
    soft = find_second_evidence(*sides, apart=["AAA-001"])
    assert soft.ok and soft.note
    hard = find_second_evidence(*sides, apart=["AAA-001"], apart_hard=["AAA-001"])
    assert not hard.ok and not hard.note and "别名互列也推翻不了" in hard.contradictions[0]


def test_fill_only_page_is_not_trusted() -> None:
    raw: dict[str, object] = {"minnano": {"name": "甲"}}
    assert set(trusted_snapshots(raw, {"minnano": "accepted"})) == {"minnano"}
    assert trusted_snapshots(raw, {"minnano": "accepted"}, {"minnano"}) == {}
