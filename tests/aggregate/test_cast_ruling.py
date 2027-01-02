"""(fork) 出演名单与共演待审的收尾裁定 (``aggregate/cast_ruling.py``). 名字全是编的."""

from dataclasses import astuple, replace

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_ruling import PagePerson, declared_total, named_in, rule_cast, writing_key
from amane.aggregate.engine import RescueTrigger, asked_rescue_sites, with_asked_sites
from amane.aggregate.page_film import PageFilmFacts
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender


def _cast(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n) for n in names]


def _pending(name: str, reason: str = "single_source") -> dict:
    return {"name": name, "status": "pending", "reason": reason, "sources": [], "groups": [], "written": {}}


def _rule(listed: list[str], sources: dict[str, list[str]], entries=(), identity=None, **kwargs):
    return rule_cast(
        _cast(*listed),
        list(entries),
        [(key, _cast(*names)) for key, names in sources.items()],
        kwargs.pop("raw", sources),
        identity or {},
        **kwargs,
    )


def _page(name: str, sites: tuple[str, ...], *args, **kwargs) -> PagePerson:
    """身份核对过的资料页."""
    return PagePerson(name, sites, *args, confirmed=sites, **kwargs)


def _by_name(result) -> dict[str, tuple[str, str]]:
    return {e["name"]: (e["status"], e["reason"]) for e in result.entries}


def test_single_official_name_without_stated_count_keeps_supporting_cast():
    """官方只列一人、片名没写人数 (单体作品): 配角照样会有, 不去人."""
    result = _rule(
        ["青空一花", "海野二葉"],
        {"dmm": ["青空一花"], "avbase": ["青空一花", "海野二葉", "山川三奈"]},
        [_pending("山川三奈")],
    )
    assert not result.removed
    assert _by_name(result)["山川三奈"] == ("pending", "single_source")


def test_official_list_matching_the_title_count_is_complete():
    sources = {"dmm": ["青空一花", "海野二葉"], "avbase": ["青空一花", "海野二葉", "山川三奈"]}
    result = _rule(["青空一花", "海野二葉"], sources, [_pending("山川三奈")], stated=2)
    assert _by_name(result)["山川三奈"] == ("withdrawn", "official_complete")
    open_slot = _rule(["青空一花", "海野二葉"], sources, [_pending("山川三奈")], stated=3)
    assert _by_name(open_slot)["山川三奈"] == ("pending", "single_source")


def test_agreeing_unofficial_lists_are_not_counter_evidence():
    sources = {"avwiki": ["青空一花"], "avbase": ["青空一花"], "javdb": ["青空一花", "山川三奈"]}
    result = _rule(["青空一花", "山川三奈"], sources, [_pending("山川三奈")])
    assert not result.removed
    assert _by_name(result)["山川三奈"] == ("pending", "single_source")


def test_partial_official_list_keeps_the_wiki_extra():
    sources = {"dmm": ["青空一花"], "sougouwiki_film": ["青空一花", "山川三奈"]}
    result = _rule(["青空一花", "山川三奈"], sources)
    assert not result.removed


def test_javbus_only_name_needs_the_wiki_and_another_site_as_counter_evidence():
    sources = {
        "dmm": ["青空一花"],
        "javbus": ["青空一花", "山川三奈"],
        "sougouwiki_film": ["青空一花"],
        "avbase": ["青空一花"],
    }
    result = _rule(["青空一花", "山川三奈"], sources)
    assert result.removed == {"山川三奈": "mirror_only"}
    assert "avbase" in result.entries[0]["basis"]
    for kept in (
        _rule(["青空一花", "山川三奈"], {k: v for k, v in sources.items() if k != "sougouwiki_film"}),
        _rule(["青空一花", "山川三奈"], sources, compilation=True),
    ):
        assert not kept.removed
        assert _by_name(kept)["山川三奈"] == ("pending", "mirror_unchecked")


def test_page_listing_before_her_first_work_is_not_added():
    result = _rule(["青空一花"], {"dmm": ["青空一花"]}, pages=[_page("山川三奈", ("javdb", "avbase"), early=True)])
    assert not result.added
    assert _by_name(result)["山川三奈"] == ("withdrawn", "before_debut")


def test_nothing_known_keeps_the_current_verdict():
    result = _rule(["青空一花"], {"avbase": ["青空一花", "山川三奈"]}, [_pending("山川三奈")])
    assert _by_name(result)["山川三奈"] == ("pending", "single_source")
    assert not result.removed and not result.added


def test_approved_person_is_never_closed():
    result = _rule(
        ["青空一花", "山川三奈"],
        {"dmm": ["青空一花"], "avbase": ["青空一花", "山川三奈"]},
        stated=1,
        approved=["山川三奈"],
    )
    assert not result.removed


def test_kana_script_difference_is_the_same_writing():
    assert writing_key("四つ葉みらい") == writing_key("四ツ葉みらい")
    result = _rule(
        ["四ツ葉みらい"],
        {"javbus": ["四ツ葉みらい"], "avbase": ["四つ葉みらい"]},
        [_pending("四つ葉みらい", "possible_rename")],
    )
    assert _by_name(result)["四つ葉みらい"] == ("withdrawn", "same_person")


def test_javlibrary_simplified_surname_matches_an_alias():
    sources = {"dmm": ["森野かな（飯塚かなこ）", "青空一花"], "javlibrary": ["饭塚加奈子", "青空一花"]}
    result = _rule(["森野かな", "青空一花"], sources, [_pending("饭塚加奈子")])
    assert _by_name(result)["饭塚加奈子"] == ("withdrawn", "same_person")


def test_unrelated_name_in_the_last_slot_is_not_a_rename():
    sources = {"dmm": ["森野かな", "青空一花"], "javlibrary": ["山川三奈", "青空一花"]}
    result = _rule(["森野かな", "青空一花"], sources, [_pending("山川三奈")])
    assert _by_name(result)["山川三奈"] == ("pending", "single_source")


def test_official_given_name_replaced_by_full_name():
    result = _rule(
        ["水野あかり"],
        {"prestige": ["あかり"], "javbus": ["水野あかり"], "avbase": ["水野あかり"]},
        [_pending("あかり", "identity_ambiguous")],
    )
    # prestige 是片商官网 (官方), 名单里同一个位置是全名
    assert _by_name(result)["あかり"] == ("withdrawn", "replaced_by_full_name")


def test_given_name_waits_when_only_the_mirror_site_writes_the_full_name():
    result = _rule(
        ["水野あかり"],
        {"prestige": ["あかり"], "javbus": ["水野あかり"]},
        [_pending("あかり", "identity_ambiguous")],
    )
    assert _by_name(result)["あかり"] == ("pending", "identity_ambiguous")
    assert "水野あかり" in result.entries[0]["basis"]


def test_unverifiable_credit_replaced_by_agreed_real_cast():
    sources = {"dmm": ["ポポ松本"], "avwiki": ["青空一花", "海野二葉"], "avbase": ["海野二葉", "青空一花"]}
    result = _rule(["ポポ松本"], sources)
    assert [a.name for a, _ in result.added] == ["青空一花", "海野二葉"]
    assert result.removed == {"ポポ松本": "unverified_credit"}


def test_established_credit_is_not_replaced():
    identity = {"ポポ松本": ActorEntity(ids=frozenset({1}), established=True)}
    sources = {"dmm": ["ポポ松本"], "avwiki": ["青空一花"], "avbase": ["青空一花"]}
    result = _rule(["ポポ松本"], sources, identity=identity)
    assert not result.added and not result.removed


def test_single_real_cast_list_needs_own_pages():
    pages = [_page("青空一花", ("javdb",)), _page("海野二葉", ("sougouwiki",))]
    sources = {"dmm": ["はな"], "avbase": ["青空一花", "海野二葉", "山川三奈"]}
    result = _rule(["はな"], sources, pages=pages)
    assert [a.name for a, _ in result.added] == ["青空一花", "海野二葉"]
    assert result.removed == {"はな": "unverified_credit"}
    weak = _rule(["はな"], sources, pages=pages[:1])
    assert not weak.added and not weak.removed


def test_listed_only_by_actor_pages_is_added_unless_official_list_is_complete():
    pages = [_page("山川三奈", ("javdb", "sougouwiki"))]
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    added = _rule(["青空一花"], sources, pages=pages)
    assert [a.name for a, _ in added.added] == ["山川三奈"]
    assert _by_name(added)["山川三奈"] == ("adopted", "actor_pages")
    solo = _rule(["青空一花"], sources, pages=pages, stated=1)
    assert not solo.added
    assert _by_name(solo)["山川三奈"] == ("withdrawn", "official_complete")
    one_site = _rule(["青空一花"], sources, pages=[_page("山川三奈", ("javdb",))])
    assert [a.name for a, _ in one_site.added] == ["山川三奈"]
    short = _rule(["青空一花"], sources, pages=[_page("はな", ("javdb", "sougouwiki"))])
    assert not short.added
    assert _by_name(short)["はな"] == ("pending", "short_name")


def test_actor_pages_never_push_the_list_past_the_title_count():
    sources = {"avbase": ["青空一花", "海野二葉"]}
    pages = [_page("山川三奈", ("javdb", "sougouwiki"))]
    over = _rule(["青空一花", "海野二葉"], sources, pages=pages, stated=2)
    assert not over.added
    assert _by_name(over)["山川三奈"] == ("pending", "count_mismatch")
    assert "2" in over.entries[0]["basis"]
    room = _rule(["青空一花", "海野二葉"], sources, pages=pages, stated=3)
    assert [a.name for a, _ in room.added] == ["山川三奈"]
    two = [*pages, _page("森野四葉", ("javdb", "sougouwiki"))]
    crowded = _rule(["青空一花", "海野二葉"], sources, pages=two, stated=3)
    assert not crowded.added
    assert {reason for _, reason in _by_name(crowded).values()} == {"count_mismatch"}


def test_one_person_written_twice_counts_once_in_an_official_list():
    """官方名单把同一人的新旧艺名各写了一遍: 不能凑满片名人数去掉另一位."""
    same = ActorEntity(ids=frozenset({1}), known_names=("青空一花", "白雲一花"))
    identity = {"青空一花": same, "白雲一花": same}
    sources = {"dmm": ["青空一花", "白雲一花", "海野二葉"], "avbase": ["青空一花", "海野二葉", "山川三奈"]}
    result = _rule(["青空一花", "海野二葉"], sources, [_pending("山川三奈")], identity, stated=3)
    assert _by_name(result)["山川三奈"] == ("pending", "single_source")


def test_declared_total_reads_the_editor_note():
    assert declared_total(["青空一花", "海野二葉ほか計3名"]) == (True, 3)


def test_full_name_credit_is_kept_when_only_one_site_writes_someone_else():
    identity = {"遠野四季": ActorEntity(ids=frozenset({7}), established=True)}
    sources = {"dmm": ["芹沢りく"], "avwiki": ["遠野四季"], "avbase": ["芹沢りこ"]}
    result = _rule(["芹沢りく"], sources, identity=identity)
    assert not result.removed and not result.added
    assert _by_name(result)["遠野四季"] == ("pending", "possible_rename")


def test_full_name_credit_is_replaced_when_two_sites_write_the_same_other_person():
    identity = {"遠野四季": ActorEntity(ids=frozenset({7}), established=True)}
    sources = {"dmm": ["時止目松本"], "avwiki": ["遠野四季"], "avbase": ["遠野四季"]}
    result = _rule(["時止目松本"], sources, identity=identity)
    assert result.removed == {"時止目松本": "unverified_credit"}
    assert [a.name for a, _ in result.added] == ["遠野四季"]


def test_one_listing_page_is_enough_when_nothing_speaks_against_it():
    """只有一个站写的演员可以用; 有反证的进待审或结案并写明, 不能没有下文."""
    sources = {"dmm": ["青空一花"]}
    page = [_page("山川三奈", ("avwiki_perfect",))]
    taken = _rule(["青空一花"], sources, pages=page)
    assert _by_name(taken)["山川三奈"] == ("adopted", "actor_pages")
    assert "avwiki_perfect" in taken.entries[0]["basis"]
    full = _rule(["青空一花"], sources, pages=page, stated=1)
    assert _by_name(full)["山川三奈"] == ("withdrawn", "official_complete")
    early = _rule(["青空一花"], sources, pages=[_page("山川三奈", ("avwiki_perfect",), early=True)])
    assert _by_name(early)["山川三奈"] == ("withdrawn", "before_debut")


def test_a_list_confirmed_by_most_of_its_people_is_taken_whole():
    """过半的人自己的资料页有本片: 整份采用, 剩下那位 (身份核对过) 一起加."""
    pages = [_page(n, ("javdb",)) for n in ("青空一花", "海野二葉")]
    sources = {"dmm": ["はな"], "avbase": ["山川三奈", "青空一花", "海野二葉"]}
    identity = {"山川三奈": ActorEntity(ids=frozenset({3}), identity_verified=True)}
    result = _rule(["はな"], sources, identity=identity, pages=pages)
    assert {a.name for a, _ in result.added} == {"山川三奈", "青空一花", "海野二葉"}
    assert _by_name(result)["山川三奈"] == ("adopted", "list_backed")


def test_namesake_or_unchecked_person_of_a_confirmed_list_waits():
    pages = [_page(n, ("javdb",)) for n in ("青空一花", "海野二葉")]
    sources = {"dmm": ["はな"], "avbase": ["山川三奈", "青空一花", "海野二葉"]}
    for identity in ({}, {"山川三奈": ActorEntity(ambiguous=True, candidates=frozenset({3, 4}))}):
        result = _rule(["はな"], sources, identity=identity, pages=pages)
        assert [a.name for a, _ in result.added] == ["青空一花", "海野二葉"]
        assert _by_name(result)["山川三奈"] == ("pending", "single_source")


def test_a_list_confirmed_by_half_or_fewer_is_not_taken():
    pages = [_page("青空一花", ("javdb",))]
    result = _rule(["はな"], {"dmm": ["はな"], "avbase": ["青空一花", "海野二葉"]}, pages=pages)
    assert not result.added and not result.removed


def test_swap_is_refused_when_two_credits_resolve_to_one_person():
    """一个署名带括号别名、另一个署名就是那个别名: 对不齐人数, 整个不换, 两个都写进待审."""
    pages = [_page("青空一花", ("javdb",))]
    sources = {"dmm": ["はな"], "avbase": ["青空一花（海野二葉）", "海野二葉"]}
    result = _rule(["はな"], sources, pages=pages)
    assert not result.removed and not result.added
    assert {_by_name(result)[n][0] for n in ("青空一花（海野二葉）", "海野二葉")} == {"pending"}


def test_romaji_credit_that_matches_nobody_keeps_the_credit():
    pages = [_page("青空一花", ("javdb",)), _page("海野二葉", ("javdb",))]
    result = _rule(["MOMO"], {"dmm": ["MOMO"], "avbase": ["青空一花", "海野二葉"]}, pages=pages)
    assert not result.added and not result.removed
    assert {_by_name(result)[n][0] for n in ("青空一花", "海野二葉")} == {"pending"}


def test_pages_of_the_listing_site_do_not_confirm_the_list():
    pages = [_page("青空一花", ("avbase",)), _page("海野二葉", ("avbase",))]
    result = _rule(["はな"], {"dmm": ["はな"], "avbase": ["青空一花", "海野二葉"]}, pages=pages)
    assert not result.added and not result.removed


def test_a_named_site_is_asked_even_without_a_trigger():
    eligible = ["sougouwiki_film", "avwiki"]
    assert with_asked_sites([], [], eligible) == ([], [])
    with asked_rescue_sites(["sougouwiki_film"]):
        assert with_asked_sites([], [], eligible) == ([RescueTrigger.COSTAR_GAP], ["sougouwiki_film"])
        reasons = [RescueTrigger.NO_ACTORS]
        assert with_asked_sites(reasons, ["avwiki"], eligible) == (reasons, ["avwiki", "sougouwiki_film"])
    with asked_rescue_sites(["javdb"]):
        assert with_asked_sites([], [], eligible) == ([], [])


def test_two_people_sharing_a_short_name_still_count_as_two():
    """短名是几位演员共用的别名: 不能和其中一位合成一个人, 否则人数碰巧对上或对不上."""
    identity = {
        "青空一花": ActorEntity(ids=frozenset({1}), known_names=("青空一花", "はな")),
        "はな": ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
    }
    sources = {"dmm": ["青空一花", "はな"], "avbase": ["青空一花", "山川三奈"]}
    result = _rule(["青空一花"], sources, [_pending("山川三奈")], identity, stated=2)
    assert _by_name(result)["山川三奈"] == ("withdrawn", "official_complete")
    bracket = {"dmm": ["青空一花（はな）", "はな"], "avbase": ["青空一花", "山川三奈"]}
    once = _rule(["青空一花"], bracket, [_pending("山川三奈")], stated=2)
    assert _by_name(once)["山川三奈"] == ("pending", "single_source")


def test_a_costar_mention_alone_only_waits_for_review():
    """别人的页面写她共演: 只是线索, 不自动加人; 官方名单完整时结案并写明."""
    sources = {"dmm": ["青空一花"]}
    mention = [_page("山川三奈", (), ("山川三奈",), False, "青空一花")]
    waiting = _rule(["青空一花"], sources, pages=mention)
    assert not waiting.added
    assert _by_name(waiting)["山川三奈"] == ("pending", "single_source")
    assert "青空一花" in waiting.entries[0]["basis"]
    full = _rule(["青空一花"], sources, pages=mention, stated=1)
    assert _by_name(full)["山川三奈"] == ("withdrawn", "official_complete")
    own = [*mention, _page("山川三奈", ("sougouwiki",))]
    assert _by_name(_rule(["青空一花"], sources, pages=own))["山川三奈"] == ("adopted", "actor_pages")


def test_credit_swap_never_drops_an_approved_or_protected_person():
    """官方只写名、别的站给了全名: 名单里那位是用户采纳过的或受保护的, 不自动换, 新名字进待审."""
    sources = {"dmm": ["はな"], "avbase": ["山川三奈"], "avwiki": ["山川三奈"]}
    assert _rule(["はな"], sources).removed == {"はな": "unverified_credit"}
    for kwargs in ({"approved": ["はな"]}, {"protected": lambda name: name == "はな"}):
        kept = _rule(["はな"], sources, **kwargs)
        assert not kept.removed and not kept.added
        assert _by_name(kept)["山川三奈"] == ("pending", "single_source")
        assert "はな" in kept.entries[0]["basis"]


def test_role_name_credit_with_one_other_source_waits_for_review():
    """官方只署角色名、只有一个来源写了真人: 名单不动, 真人进待审; 正常的署名不受影响."""
    sources = {"dmm": ["テストー松本"], "avbase": ["青空一花", "海野二葉"]}
    result = _rule(["テストー松本"], sources)
    assert not result.removed and not result.added
    assert _by_name(result) == {"青空一花": ("pending", "single_source"), "海野二葉": ("pending", "single_source")}
    plain = _rule(["山川三奈"], {"dmm": ["山川三奈"], "avbase": ["青空一花", "海野二葉"]})
    assert "青空一花" not in _by_name(plain) or _by_name(plain)["青空一花"][1] == "possible_rename"


def test_single_source_list_outvoted_by_two_independent_sites_waits_for_review():
    sources = {"javdb": ["青空一花"], "avwiki": ["海野二葉"], "avbase": ["海野二葉"]}
    result = _rule(["青空一花"], sources)
    assert not result.removed and not result.added
    assert _by_name(result) == {"海野二葉": ("pending", "single_source")}
    known = {"青空一花": ActorEntity(ids=frozenset({1}), established=True)}
    # 只有一个站写别人、现名单有两个独立站、官方给了名单、用户采纳过: 都不算
    for listed, other, kwargs in (
        (["青空一花"], {"javdb": ["青空一花"], "avbase": ["海野二葉"]}, {}),
        (
            ["青空一花"],
            {"javdb": ["青空一花"], "javlibrary": ["青空一花"], **{k: sources[k] for k in ("avwiki", "avbase")}},
            {},
        ),
        (["青空一花"], {"dmm": ["青空一花"], **{k: sources[k] for k in ("avwiki", "avbase")}}, {"identity": known}),
        (["青空一花"], sources, {"approved": {"青空一花"}}),
    ):
        assert "海野二葉" not in _by_name(_rule(listed, other, **kwargs))


@pytest.mark.parametrize(
    ("written", "found"),
    [
        ("青空一花", True),
        ("妻:青空一花ほか", True),
        ("青空 一花、白石二子", True),
        ("エキストラ：青空一花さん", True),
        ("大青空一花", False),
        ("青空一花子", False),
    ],
)
def test_a_name_is_mentioned_only_as_a_whole_name(written: str, found: bool) -> None:
    assert (writing_key("青空一花") in named_in([written])) is found


@pytest.mark.parametrize("mark", ["＋", "+", "■", "*"])
def test_symbols_between_names_break_them_apart(mark: str) -> None:
    assert writing_key("青空一花") in named_in([f"青空一花{mark}総集編"])


def test_page_candidate_listed_for_another_film_with_the_same_number_is_closed():
    """(fork) 另一部同番号片里的人: 资料页来的候选直接结案; 页面有同日同名本片的不受影响."""
    elsewhere = [("山川三奈", "XQ-1 那一条是另一部片")]
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    closed = _rule(["青空一花"], sources, pages=[_page("山川三奈", ("sougouwiki",))], elsewhere=elsewhere)
    assert not closed.added and _by_name(closed)["山川三奈"] == ("withdrawn", "other_film")
    own = _rule(["青空一花"], sources, pages=[_page("山川三奈", ("sougouwiki",), same_work=True)], elsewhere=elsewhere)
    assert _by_name(own)["山川三奈"][1] != "other_film"


def test_excluded_source_sharing_a_name_with_the_list_is_not_another_film():
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    pages = [_page("山川三奈", ("sougouwiki",))]
    other = _rule(["青空一花"], sources, pages=pages, excluded_lists=[(["山川三奈"], "javdb 那一份")])
    assert _by_name(other)["山川三奈"] == ("withdrawn", "other_film")
    shared = _rule(["青空一花"], sources, pages=pages, excluded_lists=[(["山川三奈", "青空一花"], "javdb 那一份")])
    assert _by_name(shared)["山川三奈"][1] != "other_film"


def test_given_name_only_does_not_identify_a_person_from_another_film():
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    result = _rule(["青空一花"], sources, pages=[_page("はるか", ("sougouwiki",))], elsewhere=[("はるか", "另一条")])
    assert _by_name(result)["はるか"][1] != "other_film"


def test_page_not_reread_yet_neither_adds_nor_waits():
    """(fork) 没按现行解析重读过的页面单凭它不补人、不进待审; 另有别的页面时只去掉它这一处."""
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    alone = _page("山川三奈", ("avwiki_perfect",), unread=("avwiki_perfect",))
    result = _rule(["青空一花"], sources, pages=[alone])
    assert not result.added and "山川三奈" not in _by_name(result)
    both = _page("山川三奈", ("avwiki_perfect", "javdb"), unread=("avwiki_perfect",))
    added = _rule(["青空一花"], sources, pages=[both])
    assert [keys for _, keys in added.added] == [("javdb",)]


def test_number_known_to_be_shared_holds_an_undated_page():
    """(fork) 这个番号还有另一部片、或没重读过的页面也给它挂了人: 没写日期片名的页面 (如 avbase) 不直接补人."""
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    undated = _page("山川三奈", ("avbase",))
    shared = _rule(["青空一花"], sources, pages=[undated], elsewhere=[("白石二葉", "XQ-1 那一条是另一部片")])
    # (Q567) 分不清是哪部片、分不清哪位是多的, 不是说得死的反证: 仍交人定
    assert not shared.added and _by_name(shared)["山川三奈"] == ("pending", "page_counter")
    names = ("白石二葉", "黒木四季")
    waiting = [_page(n, ("avwiki_perfect",), unread=("avwiki_perfect",)) for n in names]
    crowded = _rule(["青空一花"], sources, pages=[undated, *waiting])
    assert not crowded.added and _by_name(crowded) == {"山川三奈": ("pending", "page_counter")}


def test_page_added_person_stays_until_shown_wrong():
    """(fork) 名单上已有、当初只凭资料页补进的人: 只是依据有疑点的留着并写明疑点; 查明是另一部片的照样去掉."""
    sources = {"dmm": ["青空一花"], "javbus": ["青空一花"]}
    where = [("白石二葉", "XQ-1 那一条是另一部片")]
    for person in (
        _page("山川三奈", ("avbase",), listed=True),  # 新来的会因同番号另有一部片转待审
        _page("山川三奈", ("avwiki_perfect",), unread=("avwiki_perfect",), listed=True),
    ):
        result = _rule(["青空一花"], sources, pages=[person], elsewhere=where)
        assert _by_name(result)["山川三奈"] == ("adopted", "actor_pages")
        assert "没查明是错的" in next(e["basis"] for e in result.entries if e["name"] == "山川三奈")
    wrong = [("山川三奈", "XQ-1 那一条是另一部片")]
    unverified = _rule(["青空一花"], sources, pages=[PagePerson("山川三奈", ("avbase",), listed=True)])
    assert not unverified.added and _by_name(unverified)["山川三奈"] == ("pending", "page_unverified")
    gone = _rule(["青空一花"], sources, pages=[_page("山川三奈", ("avbase",), listed=True)], elsewhere=wrong)
    assert not gone.added and _by_name(gone)["山川三奈"] == ("withdrawn", "other_film")


_FACTS = PageFilmFacts(
    release="2016-12-19",
    studio="Kakuu",
    dates=(("dmm", "2016-12-19"), ("javbus", "2016-12-17")),
)
_CAREER = {"works_from": "2009-09-07", "works_to": "2018-02-25", "studios": ("Kakuu", "架空堂")}
_OFFICIAL = {"dmm": ["青空一花"], "javbus": ["青空一花"]}


def _checked(person: PagePerson, facts: PageFilmFacts = _FACTS):
    return _rule(["青空一花"], _OFFICIAL, pages=[person], facts=facts)


def test_page_date_written_by_any_source_is_enough():
    """(fork) 各站日期差一两天: 等于任何一个来源写的就算, 时期片商不用对."""
    result = _checked(_page("山川三奈", ("avbase",), dates=("2016-12-17",)))
    assert _by_name(result)["山川三奈"] == ("adopted", "actor_pages")


@pytest.mark.parametrize("dates", [(), ("2015-07-17",)])
def test_without_a_matching_date_both_career_and_studio_keep_her(dates: tuple[str, ...]):
    result = _checked(_page("山川三奈", ("javdb",), dates=dates, **_CAREER))
    assert _by_name(result)["山川三奈"] == ("adopted", "actor_pages")


@pytest.mark.parametrize(
    "career",
    [
        {**_CAREER, "works_to": "2016-01-01"},  # 只对上片商
        {**_CAREER, "studios": ("Betsu",)},  # 只对上时期
        {},  # 没有别的作品
    ],
)
def test_only_one_of_career_and_studio_waits_for_the_user(career: dict):
    result = _checked(_page("山川三奈", ("javdb",), **career))
    assert not result.added and _by_name(result)["山川三奈"] == ("pending", "page_unmatched")
    basis = next(e["basis"] for e in result.entries if e["name"] == "山川三奈")
    for part in ("演员页条目日期 没有", "2016-12-17 (javbus)", "她其它作品", "片商 Kakuu", "另名重合: 没有"):
        assert part in basis


def test_q517_unmatched_person_already_in_the_cast_waits_for_the_user():
    result = _checked(_page("山川三奈", ("javdb",), listed=True))
    assert not result.added
    assert _by_name(result)["山川三奈"] == ("pending", "page_unmatched_listed")


def test_another_name_of_someone_on_the_list_waits():
    """(fork) 别名或站点编号和名单上的人重合: 时期片商都对得上也不认."""
    person = _page("山川三奈", ("javdb",), kin=("青空一花",), **_CAREER)
    result = _checked(person)
    assert not result.added and _by_name(result)["山川三奈"] == ("pending", "page_unmatched")
    assert "另名重合: 青空一花" in next(e["basis"] for e in result.entries if e["name"] == "山川三奈")


def test_birthday_plays_no_part():
    for birthday in ("", "1990-01-01"):
        person = _page("山川三奈", ("javdb",), birthday=birthday, **_CAREER)
        assert _by_name(_checked(person))["山川三奈"] == ("adopted", "actor_pages")
        unmatched = _page("山川三奈", ("javdb",), birthday=birthday)
        assert _by_name(_checked(unmatched))["山川三奈"] == ("pending", "page_unmatched")


_FOUR = ["白雪一花", "若宮二葉", "及川三奈", "椎菜四季"]
_FILM_SOURCES = {key: list(_FOUR) for key in ("dmm", "avbase", "avwiki", "sougouwiki_film")}


@pytest.mark.parametrize("listed", [False, True], ids=["newcomer", "added_before"])
def test_one_own_page_does_not_add_somebody_to_an_agreed_cast(listed: bool):
    """(fork, Q296, DOCP-350 形态) 影片各来源一致写着四人, 第五位只在她本人资料页 (一个独立来源) 有本片: 不添, 以前添上的也拿下."""
    person = _page("椎名五月", ("avwiki_perfect",), listed=listed, costars=tuple(_FOUR[:3]))
    result = _rule(list(_FOUR), _FILM_SOURCES, pages=[person])
    assert not result.added
    # (Q567) 以前添上的撤下待人定 (记 page_unmatched_listed, 重算仍认得她原在名单上); 新人直接不补
    assert _by_name(result)["椎名五月"] == (
        ("pending", "page_unmatched_listed") if listed else ("withdrawn", "page_counter")
    )


def test_agreed_cast_still_takes_two_independent_pages_and_sources_that_write_her():
    """两个独立来源的资料页照旧添; 影片来源写着她的 (DOCP-354 形态) 不受影响; 影片来源不一致时也照旧."""
    two = _rule(list(_FOUR), _FILM_SOURCES, pages=[_page("椎名五月", ("avwiki_perfect", "javdb"))])
    assert [a.name for a, _ in two.added] == ["椎名五月"]
    written = {key: [*_FOUR[:3], "椎名五月"] for key in _FILM_SOURCES}
    listed = _rule(written["dmm"], written, pages=[_page("椎名五月", ("avwiki_perfect",))])
    assert not listed.removed and "椎名五月" not in _by_name(listed)
    solo = dict.fromkeys(_FILM_SOURCES, _FOUR[:1])  # 主演一人的片, 页面写她和主演共演: 配角照旧添
    support = _rule(_FOUR[:1], solo, pages=[_page("椎名五月", ("avwiki_perfect",), costars=tuple(_FOUR[:1]))])
    assert [a.name for a, _ in support.added] == ["椎名五月"]
    unsaid = _rule(list(_FOUR), _FILM_SOURCES, pages=[_page("椎名五月", ("avwiki_perfect",))])
    assert [a.name for a, _ in unsaid.added] == ["椎名五月"]
    split = {"dmm": _FOUR[:3], "avbase": _FOUR}
    open_cast = _rule(list(_FOUR), split, pages=[_page("椎名五月", ("avwiki_perfect",))])
    assert [a.name for a, _ in open_cast.added] == ["椎名五月"]


def test_q567_a_disproved_newcomer_is_not_added():
    """(fork, Q567) 条目共演者与名单零交集是反证: 直接不补、留依据 (可能是名单里某人的见 ``test_cast_counter``)."""
    person = _page("山川三奈", ("javdb",), costars=("白石二葉", "黒木四季"), **_CAREER)
    assert _by_name(_checked(person))["山川三奈"] == ("withdrawn", "page_counter")


_FIVE = ["白雪一花", "若宮二葉", "及川三奈", "椎菜四季", "花澤美玲"]
_NEW_NAMES = ["月島七海", "百田八重", "結城九美"]
_FIVE_SOURCES = {
    **dict.fromkeys(("javdb", "sougouwiki_film", "javstash", "javlibrary"), _FIVE[:4]),
    **{key: list(_FIVE) for key in ("avwiki", "avbase")},
}


def _six(*, costars=(*_FIVE[:4], *_NEW_NAMES), sites=("avwiki_perfect",), **kwargs) -> PagePerson:
    return _page("白石六花", sites, costars=tuple(costars), **kwargs)


@pytest.mark.parametrize("listed", [False, True], ids=["newcomer", "added_before"])
def test_page_entry_that_does_not_fit_the_film_on_both_sides_is_counter_evidence(listed: bool):
    """(fork, Q324, PFES-035 形态) 条目漏了多源一致的第五人, 又另列了三个哪里都没有本片的人: 不添, 以前添上的也拿下."""
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(listed=listed)])
    assert not result.added
    assert _by_name(result)["白石六花"] == (
        ("pending", "page_unmatched_listed") if listed else ("withdrawn", "page_counter")
    )
    basis = next(e["basis"] for e in result.entries if e["name"] == "白石六花")
    for part in ("一个独立来源", "花澤美玲 (avbase、avwiki)", *_NEW_NAMES):
        assert part in basis


def _added(result) -> list[str]:
    return [a.name for a, _ in result.added]


def test_brief_entry_without_new_names_still_adds_her():
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(costars=_FIVE[:2])])
    assert _added(result) == ["白石六花"]
    assert _by_name(result)["白石六花"] == ("adopted", "actor_pages")


def test_supporting_cast_of_a_solo_listing_is_still_added():
    """PFES-084 形态: 各来源只列主演, 配角的资料页互相写着对方, 还点到一位没有资料页的人."""
    lead, rest = _FIVE[:1], ["海野二葉", "山川三奈", "黒木四季"]
    sources: dict[str, list[str]] = dict.fromkeys(("dmm", "avbase", "avwiki"), lead)
    pages = [_page(n, ("sougouwiki",), costars=(*lead, *(o for o in rest if o != n), "月島七海")) for n in rest]
    assert sorted(_added(_rule(lead, sources, pages=pages))) == sorted(rest)


def test_extra_people_with_their_own_pages_are_not_unexplained():
    pages = [_six(), *(_page(n, ("sougouwiki",)) for n in _NEW_NAMES)]
    assert "白石六花" in _added(_rule(list(_FIVE), _FIVE_SOURCES, pages=pages))


def test_two_independent_pages_are_two_sources():
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(sites=("avwiki_perfect", "javdb"))])
    assert _added(result) == ["白石六花"]


@pytest.mark.parametrize("who", [("avbase",), ("javlibrary", "javbus")])
def test_omitting_a_person_only_one_group_writes_is_fine(who: tuple[str, ...]):
    sources = {
        **dict.fromkeys(("javdb", "sougouwiki_film", "javstash", "avwiki"), _FIVE[:4]),
        **{key: list(_FIVE) for key in who},
    }
    assert _added(_rule(list(_FIVE), sources, pages=[_six()])) == ["白石六花"]


def test_short_name_in_the_entry_is_paired_with_the_omitted_person():
    person = _six(costars=(*_FIVE[:4], "美玲"))
    assert _added(_rule(list(_FIVE), _FIVE_SOURCES, pages=[person])) == ["白石六花"]


def test_male_actor_written_by_a_source_is_not_unexplained():
    raw = {key: [*names, "山本男優"] if key == "javdb" else names for key, names in _FIVE_SOURCES.items()}
    person = _six(costars=(*_FIVE[:4], "山本男優"))
    assert _added(_rule(list(_FIVE), _FIVE_SOURCES, pages=[person], raw=raw)) == ["白石六花"]


def test_no_overlap_stays_with_the_existing_evidence():
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(costars=_NEW_NAMES)])
    basis = next(e["basis"] for e in result.entries if e["name"] == "白石六花")
    assert "与现名单没有一个相同" in basis and "两头" not in basis and "漏了影片" not in basis


def test_official_only_name_counts_when_the_credit_is_trusted():
    real = ["海野二葉", "山川三奈"]
    sources = {"dmm": ["青空一花"], "avwiki": list(real), "avbase": list(real)}
    person = _page("白石六花", ("avwiki_perfect",), costars=(*real, "月島七海"))
    result = _rule(["青空一花", *real], sources, pages=[person])
    assert not result.added
    assert "青空一花 (官方名单)" in next(e["basis"] for e in result.entries if e["name"] == "白石六花")


def test_official_only_name_does_not_count_once_the_credit_is_unknown():
    """官方署名查无其人、名单里有用户采纳过的不自动换人 (署名都还在名单上): 官方单独列的不算多源一致,
    条目点到了署名「はな」、漏了署名「ゆり」不算漏人."""
    real = ["海野二葉", "山川三奈"]
    sources = {"dmm": ["はな", "ゆり"], "avwiki": list(real), "avbase": list(real)}
    person = _page("白石六花", ("avwiki_perfect",), costars=("はな", *real, "月島七海"))
    pages = [person, _page(real[0], ("javdb",)), _page(real[1], ("sougouwiki",))]
    result = _rule(["はな", "ゆり"], sources, pages=pages, approved={"はな"})
    assert not result.removed
    assert _added(result) == ["白石六花"]


@pytest.mark.asyncio
async def test_engine_looks_up_the_names_in_the_page_entry():
    """条目里写的是名单上那位的旧名: 引擎要拿它问演员库, 认出是同一人, 不当成漏人加另列."""
    from amane.aggregate import aggregate
    from amane.crawlers.models import SearchQuery
    from tests.aggregate.test_engine import MockCrawler
    from tests.aggregate.test_rescue import NUMBER, _film, _priority

    old = "旧名五花"
    ids = {name: ActorEntity(ids=frozenset({i}), candidates=frozenset({i})) for i, name in enumerate(_FIVE)}
    ids[old] = ids[_FIVE[-1]]

    async def lookup(names):  # type: ignore[no-untyped-def]
        return {n: ids[n] for n in names if n in ids}

    async def cast_pages():  # type: ignore[no-untyped-def]
        return [astuple(_six(costars=(*_FIVE[:4], old), same_work=True))]

    sites = ["javdb", "avbase", "avwiki"]
    result = await aggregate(
        SearchQuery(NUMBER),
        {site: MockCrawler(_film(actors=list(_FIVE))) for site in sites},
        _priority(sites),
        load_actor_identity=lookup,
        load_cast_pages=cast_pages,
        costar_record=True,
    )
    assert [a.name for a in result.metadata.actors] == [*_FIVE, "白石六花"]


def test_page_that_names_someone_already_listed_is_not_a_newcomer() -> None:
    """演员库里某位采用了别人的资料页: 页面自己的名字已在本片名单上, 说的是名单上那位, 不提新人."""
    sources = {"javdb": ["愛野ひなた"], "javlibrary": ["愛野ひなた"]}
    own = _page("ひなた", ("javdb",), page_names=("愛野日向", "愛野ひなた"))
    assert _by_name(_rule(["愛野ひなた"], sources, pages=[own])) == {}
    other = _page("ひなた", ("javdb",), page_names=("日向みなみ",))
    assert _by_name(_rule(["愛野ひなた"], sources, pages=[other])) == {"ひなた": ("pending", "short_name")}
    kept = _page("ひなた", ("javdb",), page_names=("愛野ひなた",), listed=True)  # 库里本片已有她: 不因这一条撤下
    assert "ひなた" in _by_name(_rule(["愛野ひなた"], sources, pages=[kept]))


def test_unknown_romaji_single_credits_wait_instead_of_becoming_new_actors():
    """官方只写罗马字单名、库里认不出: 别人的别名撞上不算查得到人; 照用有页的名单, 单名进待审."""
    four = ["弥生みづき", "樋口みつは", "斎藤みなみ", "桃菜あこ"]
    readings = {"弥生みづき": "Mizuki", "斎藤みなみ": "Minami"}
    identity = {
        n: ActorEntity(ids=frozenset({i}), established=True, identity_verified=True) for i, n in enumerate(four)
    }
    identity["弥生みづき"] = ActorEntity(
        ids=frozenset({0}), established=True, identity_verified=True, known_names=("弥生みづき", "Mizuki")
    )
    identity["斎藤みなみ"] = ActorEntity(
        ids=frozenset({2}), established=True, identity_verified=True, known_names=("斎藤みなみ", "Minami")
    )
    identity["MIZUKI"] = ActorEntity(ambiguous=True, candidates=frozenset({8, 9}))
    pages = [_page(n, ("sougouwiki",), (n, *filter(None, [readings.get(n)]))) for n in four]
    result = _rule(["MINAMI", "MIZUKI"], {"dmm": ["MINAMI", "MIZUKI"], "avbase": four}, identity=identity, pages=pages)
    assert {a.name for a, _ in result.added} == set(four)
    assert set(result.removed) == {"MINAMI", "MIZUKI"}
    assert {n: _by_name(result)[n] for n in ("MINAMI", "MIZUKI")} == dict.fromkeys(
        ("MINAMI", "MIZUKI"), ("pending", "short_name")
    )


def test_q535_kana_stand_in_credit_keeps_other_names_for_review():
    """(fork, Q535) 官方署名是查无其人的只写名 / 角色名, 别的站给出真人但凑不成一致名单: 不换, 写着的人进待审."""
    sources = {"dmm": ["ナナ", "ユカ"], "javdb": ["青空一花"], "javstash": ["海野二葉", "青空一花"]}
    result = _rule(["ナナ", "ユカ"], sources)
    assert not result.added and not result.removed
    assert _by_name(result) == {"青空一花": ("pending", "single_source"), "海野二葉": ("pending", "single_source")}


@pytest.mark.parametrize(("costar", "added"), [("別人花子", []), ("青空一花", ["山川三奈"])])
def test_q517_listed_person_whose_entry_names_none_of_the_cast(costar: str, added: list[str]):
    """(fork) 当初凭资料页补进的人, 条目共演者与现名单零交集时不再因为「库里已有」留下."""
    result = _checked(_page("山川三奈", ("avbase",), dates=("2016-12-17",), listed=True, costars=(costar,)))
    assert [item.name for item, _ in result.added] == added


def _rerun(build, person: PagePerson) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    """(fork, Q567) 同一部片连跑两遍: 第二遍她「库里名单上有没有」按第一遍的记录认 (同 ``db/repos/costars.page_listed``)."""
    first = build(person)
    entry = next(e for e in first.entries if e["name"] == person.name)
    listed = (entry["status"], entry["reason"]) == ("adopted", "actor_pages") or entry[
        "reason"
    ] == "page_unmatched_listed"
    return _by_name(first), _by_name(build(replace(person, listed=listed)))


@pytest.mark.parametrize("listed", [False, True], ids=["newcomer", "added_before"])
@pytest.mark.parametrize(
    "path",
    ["strangers", "seats_taken", "entry_mismatch", "before_debut"],
)
def test_q567_the_second_recompute_gives_the_same_verdict(path: str, listed: bool):
    """(fork, Q567 复审必修 2) 名单上原有、撤下待人定的人, 再算一遍不会被当成新人按反证悄悄改成不补; 新人两遍都不补."""
    cases = {
        "strangers": (
            lambda p: _checked(p),
            _page("山川三奈", ("javdb",), costars=("白石二葉", "黒木四季"), **_CAREER),
        ),
        "seats_taken": (
            lambda p: _rule(list(_FOUR), _FILM_SOURCES, pages=[p]),
            _page("椎名五月", ("avwiki_perfect",), costars=tuple(_FOUR[:3])),
        ),
        "entry_mismatch": (lambda p: _rule(list(_FIVE), _FIVE_SOURCES, pages=[p]), _six()),
        "before_debut": (
            lambda p: _rule(["青空一花"], {"dmm": ["青空一花"]}, pages=[p]),
            _page("山川三奈", ("javdb", "avbase"), early=True),
        ),
    }
    build, person = cases[path]
    first, second = _rerun(build, replace(person, listed=listed))
    assert first == second
    expected = ("pending", "page_unmatched_listed") if listed else ("withdrawn", first[person.name][1])
    assert first[person.name] == expected


@pytest.mark.parametrize("listed", [False, True], ids=["newcomer", "added_before"])
def test_q567_costars_brought_in_only_by_an_entry_of_another_film_are_not_added(listed: bool):
    """(fork, Q567, CLUB-254 / HUNBL-156 形态) 条目判成另一部片 (``_entry_mismatch``): 只有这条条目写的共演一并不补, 留依据, 不进待审."""
    only_there = PagePerson(_NEW_NAMES[0], ("sougouwiki",), mentioned_by="白石六花")
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(listed=listed), only_there])
    assert _by_name(result)[_NEW_NAMES[0]] == ("withdrawn", "page_counter")
    basis = next(e["basis"] for e in result.entries if e["name"] == _NEW_NAMES[0])
    assert "白石六花" in basis and "不是本片" in basis
    fits = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six(costars=_FIVE[:2]), only_there])  # 条目是本片: 照旧待审
    assert _by_name(fits)[_NEW_NAMES[0]] == ("pending", "single_source")


@pytest.mark.parametrize("listed", [False, True], ids=["newcomer", "added_before"])
def test_q567_costars_of_an_entry_naming_none_of_the_cast_are_not_added(listed: bool):
    """(fork, Q567 第四轮, CLUB-254 / HUNBL-156 实际形态) 条目写的共演者与现名单一个都对不上 (``_strangers``), 条目是另一部片:
    条目带出的共演一并不补, 留依据, 不进待审. 条目点到了名单上的人时照旧待审."""
    owner = _page("山川三奈", ("sougouwiki",), costars=("白石二葉", "黒木四季"), listed=listed, **_CAREER)
    brought = [PagePerson(name, ("sougouwiki",), mentioned_by="山川三奈") for name in ("白石二葉", "黒木四季")]
    result = _checked_with(owner, *brought)
    assert _by_name(result)["山川三奈"] == (
        ("pending", "page_unmatched_listed") if listed else ("withdrawn", "page_counter")
    )
    for person in brought:
        assert _by_name(result)[person.name] == ("withdrawn", "page_counter")
        basis = next(e["basis"] for e in result.entries if e["name"] == person.name)
        assert "山川三奈" in basis and "不是本片" in basis and "与现名单没有一个相同" in basis
    fits = _checked_with(replace(owner, costars=("青空一花", "白石二葉")), brought[0])  # 条目点到了名单上的人: 照旧待审
    assert _by_name(fits)["白石二葉"] == ("pending", "single_source")
    # 另一位的条目 (点到了名单上的人) 也写了她: 不是只有另一部片的条目写她, 照旧待审
    other = _page("海野二葉", ("sougouwiki",), costars=("青空一花", "白石二葉"), **_CAREER)
    both = _checked_with(owner, other, *brought, PagePerson("白石二葉", ("sougouwiki",), mentioned_by="海野二葉"))
    assert _by_name(both)["白石二葉"] == ("pending", "single_source")
    assert _by_name(both)["黒木四季"] == ("withdrawn", "page_counter")


def _checked_with(*people: PagePerson):
    return _rule(["青空一花"], _OFFICIAL, pages=list(people), facts=_FACTS)


def test_a_javbus_only_name_in_a_seat_the_agreed_official_cast_fills_is_not_kept() -> None:
    """(fork, ⑦b) javbus 把各来源一致写的那批人里的一位换成了她: 位置有主, 素人百科没取到这部片也结案."""
    sources = {"dmm": ["青空一花"], "prestige": ["青空一花"], "javbus": ["山川三奈"]}
    for entries in ((), [_pending("山川三奈", "mirror_unchecked")]):
        result = _rule(["青空一花"], sources, entries)
        assert _by_name(result)["山川三奈"] == ("withdrawn", "mirror_only")
        assert "青空一花" in result.entries[0]["basis"]
        assert not result.removed and not result.added
    two = {"dmm": ["青空一花", "海野二葉"], "mgstage": ["海野二葉", "青空一花"], "javbus": ["青空一花", "山川三奈"]}
    assert _by_name(_rule(["青空一花", "海野二葉"], two))["山川三奈"] == ("withdrawn", "mirror_only")


@pytest.mark.parametrize(
    ("sources", "listed", "kwargs"),
    [
        # javbus 多写一位, 不是换人
        ({"dmm": ["青空一花"], "prestige": ["青空一花"], "javbus": ["青空一花", "山川三奈"]}, ["青空一花"], {}),
        # 官方只有一个独立来源组
        ({"dmm": ["青空一花"], "r18dev": ["青空一花"], "javbus": ["山川三奈"]}, ["青空一花"], {}),
        # 总集编的名单本来就不全
        ({"dmm": ["青空一花"], "prestige": ["青空一花"], "javbus": ["山川三奈"]}, ["青空一花"], {"compilation": True}),
        # 可能是同一人换了写法
        ({"dmm": ["青空一花"], "prestige": ["青空一花"], "javbus": ["一花"]}, ["青空一花"], {}),
    ],
)
def test_a_javbus_only_name_still_waits_when_the_seat_says_nothing(
    sources: dict[str, list[str]], listed: list[str], kwargs: dict
) -> None:
    name = next(n for n in sources["javbus"] if n not in listed)
    result = _rule(listed, sources, **kwargs)
    assert _by_name(result)[name] == ("pending", "mirror_unchecked")


def _mentioned(name: str = "海野二葉", owner: str = "青空一花") -> PagePerson:
    return PagePerson(name, ("sougouwiki",), mentioned_by=owner)


def _verified(**kwargs) -> ActorEntity:
    return ActorEntity(ids=frozenset({7}), identity_verified=True, **kwargs)


def test_q565_a_verified_actress_written_only_in_anothers_entry_is_added() -> None:
    """(fork, Q565 / Q560, 清单 R-01、B-12) 别人条目写的共演、演员库里身份核对过、没有反证: 补入; 官方带链接名单里没有她不算反证."""
    result = _rule(["青空一花"], _OFFICIAL, identity={"海野二葉": _verified()}, pages=[_mentioned()])
    assert _by_name(result)["海野二葉"] == ("adopted", "actor_pages")
    assert [item.name for item, _ in result.added] == ["海野二葉"]
    basis = next(e["basis"] for e in result.entries if e["name"] == "海野二葉")
    assert "青空一花" in basis and "身份核对过" in basis


@pytest.mark.parametrize(
    ("entity", "extra", "listed"),
    [
        (ActorEntity(), {}, ["青空一花"]),  # 演员库里没有: 核不过
        (ActorEntity(ids=frozenset({7})), {}, ["青空一花"]),  # 身份没核对过
        (_verified(placeholder=True), {}, ["青空一花"]),
        (_verified(gender=ActorGender.MALE), {}, ["青空一花"]),
        (_verified(), {"stated": 1}, ["青空一花"]),  # 片名写明人数, 加上她就超过
        (_verified(), {}, ["さくら"]),  # 名单里只写名的可能就是她
        (_verified(), {}, ["二葉"]),  # 名或读音对得上名单里某位
        (_verified(), {"protected": lambda _: True}, ["青空一花"]),
    ],
)
def test_q565_mentions_with_a_doubt_stay_pending(entity: ActorEntity, extra: dict, listed: list[str]) -> None:
    result = _rule(
        listed, {"javdb": listed}, identity={"海野二葉": entity}, pages=[_mentioned(owner=listed[0])], **extra
    )
    assert _by_name(result)["海野二葉"][0] == "pending"
    assert not result.added


def test_q296_one_own_page_does_not_add_a_fifth_person_to_an_agreed_four() -> None:
    """(fork, Q296, DOCP-350) 回归: 影片各来源一致写四人, 第五位只在她本人资料页 -> 不添, 演员表仍是四人."""
    person = _page("椎名五月", ("avwiki_perfect",), costars=tuple(_FOUR[:3]))
    result = _rule(list(_FOUR), _FILM_SOURCES, pages=[person])
    assert not result.added and not result.removed


def test_q324_one_entry_partly_unlike_the_agreed_cast_adds_nobody() -> None:
    """(fork, Q324, PFES-035) 回归: 只凭一条资料页条目、与多源名单部分对不上 (漏了多源一致的人又另列无据的人) -> 不加, 新人直接不补."""
    result = _rule(list(_FIVE), _FIVE_SOURCES, pages=[_six()])
    assert not result.added
    assert _by_name(result)["白石六花"] == ("withdrawn", "page_counter")


@pytest.mark.parametrize("evidence", ["birthday", "kin"])
def test_q561_a_similar_name_with_other_evidence_is_the_same_person(evidence: str) -> None:
    """(fork, Q561, 用户 12-31) 名字相近、另有名字以外的证据 (同一生日 / 站点编号别名重合): 判同一人, 不再挂待审."""
    listed = "白石ふたば"
    identity = {listed: ActorEntity(ids=frozenset({1}), birthday="1998-03-04")}
    extra: dict = {"birthday": "1998-03-04"} if evidence == "birthday" else {"kin": (listed,)}
    person = _page("海野ふたば", ("javdb",), **extra)
    result = _rule([listed], {"dmm": [listed]}, identity=identity, pages=[person])
    assert not result.added
    assert _by_name(result)["海野ふたば"] == ("withdrawn", "same_person")
    assert listed in next(e["basis"] for e in result.entries if e["name"] == "海野ふたば")


@pytest.mark.parametrize("evidence", ["birthday", "kin"])
def test_q561_an_approved_actress_is_not_closed_as_the_same_person(evidence: str) -> None:
    """(fork, Q561) 用户在待审里采纳过的人不能再按「与名单里某位是同一人」结案: 照样补进名单."""
    listed = "白石ふたば"
    identity = {listed: ActorEntity(ids=frozenset({1}), birthday="1998-03-04")}
    extra: dict = {"birthday": "1998-03-04"} if evidence == "birthday" else {"kin": (listed,)}
    person = _page("海野ふたば", ("javdb",), **extra)
    result = _rule([listed], {"dmm": [listed]}, identity=identity, pages=[person], approved=("海野ふたば",))
    assert "海野ふたば" in [a.name for a, _ in result.added]
    assert _by_name(result).get("海野ふたば", ("", ""))[1] != "same_person"


def test_q561_a_similar_name_without_other_evidence_still_waits() -> None:
    """(fork, Q561) 只有名字相近: 照旧待审."""
    person = _page("海野ふたば", ("javdb",))
    result = _rule(["白石ふたば"], {"dmm": ["白石ふたば"]}, pages=[person])
    assert _by_name(result)["海野ふたば"][0] == "pending"
