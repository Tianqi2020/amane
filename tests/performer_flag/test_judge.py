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
    return LibraryFilm(
        mid,
        number,
        key_of_number(number),
        frozenset(match_key(n) for n in web),
        web_writings={match_key(n): n for n in web},
        dmm_names=dmm,
    )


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


def r18_works(aid: int, keys: set[str], *, total: int, flagged: int, cats: tuple[str, ...] = ()) -> R18Works:
    return R18Works(aid, frozenset(keys), total=total, flagged=flagged, category_names=cats)


def test_two_source_mutual_proof_confirms_actor_without_shared_work() -> None:
    # 库内一部片署名「星野あめり」, 对上 r18dev 里那一位 (作品有交集), 她的署名作品 3/4 带类目
    r18 = {
        match_key("星野あめり"): [
            r18_works(7, {"zzz:9", "a:1", "a:2"}, total=4, flagged=3, cats=("ニューハーフ",)),
        ]
    }
    result = judge(
        [entry("a", "星野あめり")],
        [],
        [actor(1, "星野あめり")],
        [film(10, "ZZZ-009", web=("星野あめり",))],
        r18,
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert {e["kind"] for e in result.actors[1].evidence} == {"source_entry", "r18dev_stats"}
    assert PerformerCategory.NEWHALF in result.actors[1].categories


@pytest.mark.parametrize(("total", "flagged"), [(2, 2), (5, 2), (10, 5)])
def test_r18_mutual_proof_thresholds_not_met(total: int, flagged: int) -> None:
    r18 = {match_key("星野あめり"): [r18_works(7, {"zzz:9"}, total=total, flagged=flagged)]}
    result = judge(
        [entry("a", "星野あめり")],
        [],
        [actor(1, "星野あめり")],
        [film(10, "ZZZ-009", web=("星野あめり",))],
        r18,
    )
    assert result.actors[1].level is FlagLevel.NAME_ONLY


def test_r18_same_name_other_person_is_not_evidence_for_single_name_actor() -> None:
    """库里普通女优「ひな」, NHpedia 与 r18dev 也各有一个「ひな」: r18dev 那位作品与库内无交集, 不锚定, 不算证据."""
    r18 = {match_key("ひな"): [r18_works(9, {"nh:1", "nh:2", "nh:3"}, total=3, flagged=3, cats=("ニューハーフ",))]}
    result = judge(
        [entry("a", "ひな")],
        [work("a", "NHX-001"), work("a", "NHX-002")],
        [actor(1, "ひな")],
        [film(10, "ABC-100", web=("ひな",))],
        r18,
    )
    assert result.actors[1].level is FlagLevel.NAME_ONLY
    assert not result.actors[1].prompted
    assert result.films[10].level is FlagLevel.NAME_ONLY
    assert not result.films[10].prompted


def test_r18_only_the_anchored_person_counts_when_several_share_the_name() -> None:
    r18 = {
        match_key("星野あめり"): [
            r18_works(1, {"zzz:9", "n:1"}, total=2, flagged=0),  # 对上库内作品, 但不带类目
            r18_works(2, {"q:1", "q:2", "q:3"}, total=3, flagged=3, cats=("ニューハーフ",)),  # 同名别人
        ]
    }
    result = judge(
        [entry("a", "星野あめり")],
        [],
        [actor(1, "星野あめり")],
        [film(10, "ZZZ-009", web=("星野あめり",))],
        r18,
    )
    assert result.actors[1].level is FlagLevel.NAME_ONLY


def test_r18_anchored_work_shared_with_list_confirms_with_common_number() -> None:
    r18 = {match_key("星野あめり"): [r18_works(1, {"zzz:9", "real:100"}, total=2, flagged=0)]}
    result = judge(
        [entry("a", "星野あめり")],
        [work("a", "REAL-100")],
        [actor(1, "星野あめり")],
        [film(10, "ZZZ-009", web=("星野あめり",))],
        r18,
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.actors[1].evidence[0]["common_numbers"] == ["real:100"]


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


def test_is_single_name_normalises_half_width_kana() -> None:
    from amane.performer_flag.judge import is_single_name

    assert is_single_name("ﾋﾅ")  # 半角片假名 NFKC 后是「ヒナ」


def test_official_credits_decide_real_923_shape() -> None:
    """REAL-923: 官方署名只有木下ひまり, 那々未只有 javbus 列出 -> 无标记 (演员 那々未 确认也不波及此片)."""
    from amane.performer_flag.library import film_from_row

    raw = {
        "dmm": {"actors": ["木下ひまり（花沢ひまり）"], "tags": []},
        "javbus": {"actors": ["那々未", "花沢ひまり"], "tags": []},
        "local_nfo": {"actors": ["那々未", "木下ひまり"], "tags": []},
    }
    real = film_from_row(327, "REAL-923", raw)
    other = film(11, "REAL-100", web=("那々未",))
    result = judge(
        [entry("a", "那々未", cats=(C.NEWHALF,))],
        [work("a", "REAL-100")],
        [actor(1, "那々未"), actor(2, "木下ひまり", "花沢ひまり")],
        [real, other],
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert 327 not in result.films
    assert result.films[11].level is FlagLevel.CONFIRMED


def test_stars_416_shape_single_name_credit_is_not_prompted_despite_polluted_alias() -> None:
    """演员「アンナ」别名混入名单里的「桃谷りり」, 名单里还有单名「アンナ」: 片 STARS-416 署名只有アンナ -> 只同名且不提示."""
    result = judge(
        [entry("a", "桃谷りり"), entry("b", "アンナ")],
        [work("a", "AAA-001"), work("b", "BBB-001")],
        [actor(1, "アンナ", "桃谷りり")],
        [film(10, "AAA-001", web=("桃谷りり",)), film(11, "STARS-416", web=("アンナ",))],
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    flag = result.films.get(11)
    assert flag is None or not flag.prompted


def test_same_name_other_person_films_do_not_inherit_the_anchored_one() -> None:
    """同名两个人 (r18dev id 100 普通女优 / id 200 ニューハーフ): 库里只有 id 200 的一部片, 演员「ひな」判确认,
    但 id 100 署名的片不能因此成疑似 (N1); 只有 id 200 作品里的片才算."""

    def r18_works(aid: int, numbers: tuple[str, ...], flagged: int, cats: tuple[str, ...] = ()) -> R18Works:
        return R18Works(aid, frozenset(key_of_number(n) or "" for n in numbers), len(numbers), flagged, cats)

    result = judge(
        [entry("hina", "ひな", cats=(C.NEWHALF,))],
        [],
        [actor(1, "ひな")],
        [film(1, "NHX-001", web=("ひな",)), film(2, "ABC-001", web=("ひな",)), film(3, "ABC-002", web=("ひな",))],
        {
            match_key("ひな"): [
                r18_works(100, ("ABC-001", "ABC-002"), 0),
                r18_works(200, ("NHX-001", "NHX-002", "NHX-003"), 3, ("ニューハーフ",)),
            ]
        },
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.films[1].level is FlagLevel.SUSPECTED
    for mid in (2, 3):  # 同名另一个人的片: 只同名, 单名不提示
        assert result.films[mid].level is FlagLevel.NAME_ONLY and not result.films[mid].prompted


def test_unofficial_name_evidence_shows_original_writing() -> None:
    f = LibraryFilm(
        1,
        "REAL-923",
        key_of_number("REAL-923"),
        frozenset({match_key("某")}),
        web_writings={match_key("某"): "某"},
        unofficial_names={match_key("那々未"): ("javbus",)},
        unofficial_writings={match_key("那々未"): "那々未"},
        dmm_names=("ニューハーフ",),
    )
    result = judge([entry("a", "那々未", cats=(C.NEWHALF,))], [], [], [f])
    item = next(e for e in result.films[1].evidence if e["kind"] == "unofficial_name")
    assert item["name"] == "那々未"


def _r18(aid: int, numbers: tuple[str, ...], flagged: int = 0, cats: tuple[str, ...] = ()) -> R18Works:
    return R18Works(aid, frozenset(key_of_number(n) or "" for n in numbers), len(numbers), flagged, cats)


_HINA_FILMS = (
    film(1, "NHX-001", web=("ひな",)),
    film(2, "ABC-001", web=("ひな",)),
    film(3, "ABC-002", web=("ひな",)),
)


def _assert_other_person(result: object, *mids: int) -> None:
    from amane.performer_flag.judge import Judgment

    assert isinstance(result, Judgment)
    for mid in mids:
        assert result.films[mid].level is FlagLevel.NAME_ONLY, mid
        assert not result.films[mid].prompted, mid


def test_same_name_other_person_split_applies_when_confirmed_by_listed_number_in_library() -> None:
    """F1: 演员靠「名单作品 ∩ 库内作品」判确认 (不靠互证): id 200 只有 2 部 (不够互证) 但有名单列出的 NHX-001,
    所以 id 200 是名单里那位; id 100 的片是同名别人的, 不当疑似."""
    result = judge(
        [entry("hina", "ひな", cats=(C.NEWHALF,))],
        [work("hina", "NHX-001")],
        [actor(1, "ひな")],
        list(_HINA_FILMS),
        {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002")), _r18(200, ("NHX-001", "NHX-002"))]},
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.films[1].level is FlagLevel.CONFIRMED
    _assert_other_person(result, 2, 3)


def test_same_name_other_person_split_applies_when_confirmed_by_anchored_r18_work() -> None:
    """演员靠「名单作品 ∩ r18dev 锚定作品」判确认 (库里没有名单列出的片): 同样按 r18dev id 分人."""
    result = judge(
        [entry("hina", "ひな", cats=(C.NEWHALF,))],
        [work("hina", "NHX-009")],
        [actor(1, "ひな")],
        list(_HINA_FILMS),
        {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002")), _r18(200, ("NHX-001", "NHX-009"))]},
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    assert result.films[1].level is FlagLevel.SUSPECTED
    _assert_other_person(result, 2, 3)


def test_same_name_other_person_split_applies_to_list_alias() -> None:
    """名单条目的别名 (「那々未」条目别名「ひな」) 对上库里的 ひな, 也按同一规则分人."""
    result = judge(
        [entry("nanami", "那々未", "ひな", cats=(C.NEWHALF,))],
        [work("nanami", "NHX-001")],
        [actor(1, "ひな")],
        list(_HINA_FILMS),
        {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002")), _r18(200, ("NHX-001",))]},
    )
    assert result.actors[1].level is FlagLevel.CONFIRMED
    _assert_other_person(result, 2, 3)


def test_film_also_in_proven_works_stays_suspected() -> None:
    """本片番号同时在名单那位 (id 200) 的作品里 (同名两人共演等): 不降级."""
    result = judge(
        [entry("hina", "ひな", cats=(C.NEWHALF,))],
        [work("hina", "NHX-001")],
        [actor(1, "ひな")],
        list(_HINA_FILMS),
        {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002")), _r18(200, ("NHX-001", "ABC-002"))]},
    )
    _assert_other_person(result, 2)
    assert result.films[3].level is FlagLevel.SUSPECTED


def test_small_flagged_split_account_is_not_treated_as_other_person() -> None:
    """同一个人在 DMM 被拆成两个 id: 小号只有 2 部但都带类目 -> 不当别人, 它的片仍是疑似."""
    result = judge(
        [entry("hina", "ひな", cats=(C.NEWHALF,))],
        [work("hina", "NHX-001")],
        [actor(1, "ひな")],
        list(_HINA_FILMS),
        {
            match_key("ひな"): [
                _r18(200, ("NHX-001", "NHX-002")),
                _r18(201, ("ABC-001", "ABC-002"), flagged=2, cats=("ニューハーフ",)),
            ]
        },
    )
    assert result.films[2].level is FlagLevel.SUSPECTED
    assert result.films[3].level is FlagLevel.SUSPECTED


def test_unproven_list_person_downgrades_only_clearly_other_person() -> None:
    """名单那位不在 r18dev 里 (认不出是哪个 id): 作品 >= 3 部却一部不带类目的 id 100 是别人 -> 降级;
    只有 2 部的拿不准 -> 不降级 (仍是疑似)."""
    entries = [entry("hina", "ひな", cats=(C.NEWHALF,))]
    works = [work("hina", "NHX-001")]
    films = [*_HINA_FILMS, film(4, "ABC-003", web=("ひな",))]
    clear = judge(
        entries, works, [actor(1, "ひな")], films, {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002", "ABC-003"))]}
    )
    assert clear.actors[1].level is FlagLevel.CONFIRMED
    _assert_other_person(clear, 2, 3, 4)
    unsure = judge(entries, works, [actor(1, "ひな")], films, {match_key("ひな"): [_r18(100, ("ABC-001", "ABC-002"))]})
    assert all(unsure.films[mid].level is FlagLevel.SUSPECTED for mid in (2, 3, 4))


def test_without_r18_every_film_of_confirmed_name_is_suspected() -> None:
    """没有 r18dev 数据时分不出人: 照规格, 确认演员的其它片都是疑似."""
    result = judge([entry("hina", "ひな")], [work("hina", "NHX-001")], [actor(1, "ひな")], list(_HINA_FILMS))
    assert result.films[1].level is FlagLevel.CONFIRMED
    assert result.films[2].level is FlagLevel.SUSPECTED
