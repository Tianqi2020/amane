"""判定: 四种证据等级与边界 (单名只同名不提示、旧 NFO 署名不算、DMM 类目片级确认、两源互证、别名污染不沾光)."""

import pytest

from amane.performer_flag.judge import LibraryActor, LibraryFilm, R18Works, judge
from amane.performer_flag.kinds import CategoryBasis, FlagLevel, ListSource, PerformerCategory, SourceActor, SourceWork
from amane.performer_flag.numbers import key_of_number
from amane.utils.name_key import match_key

C = PerformerCategory


def entry(
    key: str, name: str, *names: str, source: ListSource = ListSource.NHPEDIA, cats: tuple[C, ...] = ()
) -> SourceActor:
    bases = tuple(CategoryBasis(str(source), "定义句", category) for category in cats)
    return SourceActor(source, key, name, (name, *names), f"https://x/{key}", categories=cats, bases=bases)


def work(
    actor_key: str, number: str, *, source: ListSource = ListSource.NHPEDIA, cast: int | None = None
) -> SourceWork:
    key = key_of_number(number) or ""
    return SourceWork(source, actor_key, number, key, number, f"https://x/{number}", cast_size=cast)


def film(mid: int, number: str, web: tuple[str, ...] = (), dmm: tuple[str, ...] = ()) -> LibraryFilm:
    return LibraryFilm(mid, number, key_of_number(number), frozenset(match_key(n) for n in web), dmm)


def actor(aid: int, name: str, *aliases: str) -> LibraryActor:
    return LibraryActor(aid, name, tuple(aliases))


def test_actor_with_shared_work_is_confirmed_and_film_is_suspected() -> None:
    result = judge(
        [entry("a", "那々未", cats=(C.NEWHALF,))],
        [work("a", "REAL-100")],
        [actor(1, "那々未")],
        [film(10, "REAL-100", web=("那々未",)), film(11, "XXX-001", web=("那々未",))],
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.actors[1].prompted
    # REAL-100 在名单作品里且署名对得上 -> 片级确认; 另一部只靠演员 -> 疑似
    assert result.films[10].level is FlagLevel.CONFIRMED
    assert result.films[11].level is FlagLevel.SUSPECTED
    assert [e["kind"] for e in result.films[11].evidence] == ["actor"]


def test_single_name_with_only_same_name_is_not_prompted_but_recorded() -> None:
    result = judge(
        [entry("a", "ひな")], [work("a", "AAA-001")], [actor(1, "ひな")], [film(10, "ZZZ-009", web=("ひな",))]
    )
    assert result.actors[1].level is FlagLevel.NAME_ONLY
    assert not result.actors[1].prompted
    assert result.films[10].level is FlagLevel.NAME_ONLY
    assert not result.films[10].prompted


def test_long_name_with_only_same_name_is_prompted_as_name_only() -> None:
    result = judge([entry("a", "星野あめり")], [], [actor(1, "星野あめり")], [film(10, "ZZZ-009", web=("星野あめり",))])
    assert result.actors[1].level is FlagLevel.NAME_ONLY
    assert result.actors[1].prompted
    assert result.films[10].prompted


def test_old_nfo_only_credit_does_not_flag_the_film() -> None:
    # 署名只来自旧 NFO (web_names 为空) 的影片不挂演员的标记 (Q178)
    result = judge(
        [entry("a", "那々未")],
        [work("a", "REAL-100")],
        [actor(1, "那々未")],
        [film(20, "REAL-100", web=("那々未",)), film(10, "ZZZ-009", web=())],
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert 10 not in result.films


def test_actor_without_shared_work_is_only_name_when_no_library_overlap() -> None:
    result = judge(
        [entry("a", "星野あめり")],
        [work("a", "REAL-100")],
        [actor(1, "星野あめり")],
        [film(10, "ZZZ-009", web=("星野あめり",))],
    )
    assert result.actors[1].level is FlagLevel.NAME_ONLY


def test_dmm_category_confirms_the_film_without_any_list_source() -> None:
    result = judge([], [], [], [film(10, "ZZZ-009", dmm=("ニューハーフ", "巨乳"))])
    flag = result.films[10]
    assert flag.level is FlagLevel.CONFIRMED
    assert flag.categories == (C.NEWHALF,)
    assert flag.evidence == [{"kind": "dmm_category", "name": "ニューハーフ", "category": "newhalf"}]


def test_film_listed_by_source_with_sole_actor_is_confirmed_without_matching_credit() -> None:
    result = judge([entry("a", "那々未")], [work("a", "REAL-100", cast=1)], [], [film(10, "REAL-100")])
    assert result.films[10].level is FlagLevel.CONFIRMED
    assert result.films[10].evidence[0]["by"] == "sole_actor"


def test_film_listed_by_source_with_several_actors_needs_matching_credit() -> None:
    result = judge([entry("a", "那々未")], [work("a", "REAL-100", cast=2)], [], [film(10, "REAL-100", web=("別人",))])
    assert 10 not in result.films


def test_two_source_mutual_proof_confirms_actor_without_shared_work() -> None:
    r18 = {
        match_key("星野あめり"): R18Works(
            frozenset({"a:1", "a:2", "a:3"}), total=4, flagged=3, category_names=("ニューハーフ",)
        )
    }
    result = judge([entry("a", "星野あめり")], [], [actor(1, "星野あめり")], [], r18)
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert {e["kind"] for e in result.actors[1].evidence} == {"source_entry", "r18dev_stats"}
    assert PerformerCategory.NEWHALF in result.actors[1].categories


@pytest.mark.parametrize(("total", "flagged"), [(2, 2), (5, 2), (10, 5)])
def test_r18_mutual_proof_thresholds_not_met(total: int, flagged: int) -> None:
    r18 = {match_key("星野あめり"): R18Works(frozenset(), total=total, flagged=flagged)}
    result = judge([entry("a", "星野あめり")], [], [actor(1, "星野あめり")], [], r18)
    assert result.actors[1].level is FlagLevel.NAME_ONLY


def test_alias_pollution_does_not_flag_films_credited_by_the_stage_name() -> None:
    # 演员记录 アンナ 的别名里混进了名单里的「桃谷りり」(STARS-416 的情形): 影片署名是 アンナ, 不沾别名的光
    result = judge(
        [entry("a", "桃谷りり")],
        [work("a", "AAA-001")],
        [actor(1, "アンナ", "桃谷りり")],
        [film(10, "AAA-001", web=("桃谷りり",)), film(11, "STARS-416", web=("アンナ",))],
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.films[10].level is FlagLevel.CONFIRMED
    assert 11 not in result.films


def test_film_categories_are_union_of_own_and_actor_categories() -> None:
    result = judge(
        [entry("a", "那々未", cats=(C.NEWHALF,))],
        [work("a", "REAL-100")],
        [actor(1, "那々未")],
        [film(10, "REAL-100", web=("那々未",), dmm=("女装・男の娘",))],
    )
    assert set(result.films[10].categories) == {C.NEWHALF, C.CROSSDRESS_ANY}


def test_is_single_name_boundaries() -> None:
    from amane.performer_flag.judge import is_single_name

    assert is_single_name("ひな") and is_single_name("あおい") and is_single_name("AIKA") and is_single_name("ミナ")
    assert not is_single_name("ひなたん")
    assert not is_single_name("那々未")
    assert not is_single_name("星野あめり")
