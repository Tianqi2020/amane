"""(fork) 只凭演员资料页补人的两道门槛: 身份记录核对过, 且没有反证 (``aggregate/cast_counter.py``). 名字全是编的."""

from typing import Any

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_ruling import CastRuling, PagePerson, rule_cast
from amane.crawlers.models import FilmActor


def _page(name: str, sites: tuple[str, ...] = ("sougouwiki",), **kwargs: Any) -> PagePerson:
    kwargs.setdefault("confirmed", sites)
    return PagePerson(name, sites, **kwargs)


def _rule(listed: list[str], pages: list[PagePerson], identity=None, **kwargs: Any) -> CastRuling:
    cast = [FilmActor(name=n) for n in listed]
    return rule_cast(cast, [], [("dmm", cast)], {"dmm": listed}, identity or {}, pages=pages, **kwargs)


def _known(*names: str) -> ActorEntity:
    return ActorEntity(ids=frozenset({1}), known_names=names)


def _held(result: CastRuling, name: str, status: str = "withdrawn") -> tuple[str, str]:
    assert not result.added
    entry = next(e for e in result.entries if e["name"] == name)
    # (Q567) 反证说得死的直接不补; 「可能是名单里某人」、分不清哪位多出来的仍交人定
    assert entry["status"] == (status if entry["reason"] == "page_counter" else "pending")
    return entry["reason"], entry["basis"]


def _added(result: CastRuling) -> list[str]:
    return [a.name for a, _ in result.added]


CROWD = ["山川三奈", "森野四葉", "星野五月", "川村六花"]

WRONG: list[tuple[str, list[str], list[PagePerson], dict[str, ActorEntity], dict[str, Any], str]] = [
    ("same_number_one_source", ["青空一花"], [_page("山川三奈")], {}, {"other_film": ["r18dev"]}, "r18dev"),
    ("same_number_her_film", ["青空一花"], [_page("山川三奈")], {}, {"other_film": ["javbus", "javlibrary"]}, "同番号"),
    ("same_number_many_films", ["青空一花"], [_page("山川三奈", ("javdb",), years_after=10)], {},
     {"other_film": ["mgstage"]}, "年代对不上"),
    ("same_number_compilation", ["青空一花"], [_page("山川三奈", ("avbase",))], {}, {"other_film": ["javdb"]}, "同番号"),
    ("solo_film_gets_a_crowd", ["青空一花"], [_page(n, ("avwiki_perfect",)) for n in CROWD], {}, {}, "加 4 人"),
    ("crowd_holds_other_sites_too", ["青空一花"],
     [_page("山川三奈", ("avbase",)), *(_page(n, ("avwiki_perfect",)) for n in CROWD[1:])], {}, {}, "加 3 人"),
    ("era_does_not_fit", ["青空一花"], [_page("山川三奈", ("avwiki_perfect",), years_after=16)], {}, {}, "晚 16 年"),
    ("listed_given_is_her_reading", ["わかば"], [_page("城田若葉")], {"城田若葉": _known("しろたわかば")}, {}, "わかば"),
    ("listed_given_is_part_of_her_reading", ["広田みやこ"], [_page("百合野都")],
     {"百合野都": _known("ゆりのみやこ", "Miyako Yurino")}, {}, "ゆりのみやこ"),
    ("given_only_matches_a_listed_alias", ["青空みおり", "海野二葉"], [_page("杏子", ("avwiki_perfect",))],
     {"青空みおり": _known("青空みおり", "水瀬杏子")}, {}, "水瀬杏子"),
    ("given_only_matches_a_listed_name", ["今野杏子", "海野二葉"], [_page("杏子", ("avwiki_perfect",))], {}, {}, "今野杏子"),
    ("given_only_matches_full_name", ["花村美鈴"], [_page("美鈴", ("avwiki_perfect",))], {}, {}, "花村美鈴"),
    ("page_names_other_costars", ["青空一花", "海野二葉"], [_page("山川三奈", costars=("森野四葉", "星野五月"))], {}, {},
     "没有一个相同"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("listed", "pages", "identity", "kwargs", "evidence"),
    [case[1:] for case in WRONG],
    ids=[case[0] for case in WRONG],
)
def test_counter_evidence_keeps_the_person_out(
    request: pytest.FixtureRequest,
    listed: list[str],
    pages: list[PagePerson],
    identity: dict[str, ActorEntity],
    kwargs: dict[str, Any],
    evidence: str,
) -> None:
    result = _rule(listed, pages, identity, **kwargs)
    case = request.node.callspec.id
    waits = case in ("solo_film_gets_a_crowd", "crowd_holds_other_sites_too") or "given" in case
    reason, basis = _held(result, pages[0].name, "pending" if waits else "withdrawn")
    assert reason == "page_counter"
    assert evidence in basis
    assert not result.added


@pytest.mark.parametrize(
    ("listed", "names"),
    [
        (["青空一花", "海野二葉"], ["山川三奈"]),
        (["青空一花"], ["山川三奈"]),
        (["青空一花", "海野二葉"], ["山川三奈", "森野四葉", "星野五月"]),
    ],
    ids=["unchecked_in_multi_cast", "unchecked_in_solo_film", "several_unchecked"],
)
def test_unverified_pages_wait_for_review(listed: list[str], names: list[str]) -> None:
    result = _rule(listed, [_page(n, confirmed=()) for n in names])
    assert not result.added
    for name in names:
        assert _held(result, name)[0] == "page_unverified"


def test_one_verified_page_is_enough() -> None:
    assert _added(_rule(["青空一花"], [_page("山川三奈", ("javdb", "avbase"), confirmed=("avbase",))])) == ["山川三奈"]


@pytest.mark.parametrize(
    ("listed", "pages"),
    [
        (["青空一花"], [_page("山川三奈", ("avwiki_perfect",))]),
        (["青空一花", "海野二葉"], [_page("山川三奈"), _page("森野四葉")]),
        # 一个站一人: 不算一次加好几人
        (["青空一花"], [_page("山川三奈"), _page("森野四葉", ("javdb",))]),
        # 页面条目把名单里那位和另一位写成共演者 (连同说明写在一起)
        (["青空一花"], [_page("山川三奈", costars=("青空一花\tエキストラ：森野四葉", "星野五月")), _page("森野四葉")]),
        (["青空一花"], [_page("山川三奈"), _page("森野四葉", costars=("青空一花", "山川三奈"))]),
        (["青空一花"], [_page("山川三奈", costars=("青空一花　妻：森野三奈",))]),
        # 名只有一个字、或只是名里有相同的字: 不算同一人
        (["青空一花"], [_page("白石花")]),
        (["花村美鈴"], [_page("美雪")]),
    ],
    ids=[
        "single_page", "multi_cast_gets_two", "one_per_site", "entry_names_the_lead_with_labels",
        "entry_names_both", "entry_names_the_lead", "one_character_name", "different_given_name",
    ],
)  # fmt: skip
def test_nothing_against_it_is_added(listed: list[str], pages: list[PagePerson]) -> None:
    assert _added(_rule(listed, pages)) == [p.name for p in pages]


def test_a_person_the_user_approved_is_added_despite_counter_evidence() -> None:
    result = _rule(["青空一花"], [_page("山川三奈", confirmed=())], other_film=["javbus"], approved=["山川三奈"])
    assert _added(result) == ["山川三奈"]
    assert [(e["status"], e["reason"]) for e in result.entries] == [("adopted", "approved")]


def test_a_crowd_that_the_title_count_accounts_for_is_added() -> None:
    pages = [_page("山川三奈"), _page("森野四葉")]
    assert _added(_rule(["青空一花"], pages, stated=3)) == ["山川三奈", "森野四葉"]
    for stated in (None, 2):
        result = _rule(["青空一花"], pages, stated=stated)
        assert not result.added and {e["reason"] for e in result.entries} == {"page_counter"}


def test_full_names_with_different_birthdays_are_two_people() -> None:
    def judge(listed: str, name: str, hers: str, theirs: str) -> CastRuling:
        entity = ActorEntity(ids=frozenset({1}), birthday=theirs)
        return _rule([listed], [_page(name, birthday=hers)], {listed: entity})

    assert _added(judge("水谷あおい", "枢木あおい", "1995-01-02", "1998-03-04")) == ["枢木あおい"]
    # (Q561, 用户 12-31) 名字相近且生日相同: 另有证据, 认作名单里那位, 不补
    same = judge("水谷あおい", "枢木あおい", "1995-01-02", "1995-01-02")
    assert not same.added
    assert (same.entries[0]["status"], same.entries[0]["reason"]) == ("withdrawn", "same_person")
    assert "1995-01-02" in same.entries[0]["basis"]
    # 缺一边生日、或有一边只写名: 照旧算反证
    for listed, name, hers, theirs in [
        ("水谷あおい", "枢木あおい", "", "1998-03-04"),
        ("水谷あおい", "枢木あおい", "1995-01-02", ""),
        ("水谷あおい", "あおい", "1995-01-02", "1998-03-04"),
    ]:
        result = judge(listed, name, hers, theirs)
        assert not result.added and result.entries[0]["reason"] in ("page_counter", "short_name")


def test_an_entry_matching_this_film_outweighs_another_film_under_the_number() -> None:
    assert _added(_rule(["青空一花"], [_page("山川三奈", same_work=True)], other_film=["javbus"])) == ["山川三奈"]
    result = _rule(["青空一花"], [_page("山川三奈")], other_film=["javbus"])
    assert _held(result, "山川三奈")[0] == "page_counter"


def test_a_name_that_is_only_the_end_of_the_other_is_not_a_full_name() -> None:
    """两个字的名 (美玲) 认不出是只写名: 它是对方名字的末尾时, 生日不同也照旧算反证."""
    entity = ActorEntity(ids=frozenset({1}), birthday="1998-03-04")
    for listed, name in [("花村美鈴", "美鈴"), ("美鈴", "花村美鈴")]:
        result = _rule([listed], [_page(name, birthday="1995-01-02")], {listed: entity})
        assert _held(result, name, "pending")[0] == "page_counter"
