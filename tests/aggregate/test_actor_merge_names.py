"""演员名单合成: 全是占位 / 人数 / 匿名写法的名单当作没有名单; 改名配对不把同名单里的两个人、
或库里已知的人配给单站独有的人."""

from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
from amane.crawlers.models import FilmActor

PRESTIGE, BUS, AVBASE, DB, LIB, AVWIKI = "prestige", "javbus", "avbase", "javdb", "javlibrary", "avwiki"


def _list(*names: str) -> list[FilmActor]:
    return [FilmActor(name=name) for name in names]


def _names(actors: list[FilmActor]) -> list[str]:
    return [item.name for item in actors]


def _raw(name: str) -> FilmActor:
    """绕开构造时的清洗, 模拟旧快照里已经存着的写法."""
    return FilmActor.model_construct(name=name)


# ---------------------------------------------------------------- 占位名单不当主选


def test_head_count_list_is_not_the_primary() -> None:
    merged = merge_actor_lists(
        [(PRESTIGE, [_raw("素人4名")]), (BUS, _list("甲子", "乙美")), (AVBASE, _list("甲子", "乙美"))]
    )
    assert merged.primary_source == BUS
    assert _names(merged.actors) == ["甲子", "乙美"]


def test_descriptor_plus_count_variants_are_nameless() -> None:
    for text in ("女優 3名", "素人女性4名", "ほか計5名"):
        merged = merge_actor_lists([(PRESTIGE, [_raw(text)]), (BUS, _list("甲子")), (AVBASE, _list("甲子"))])
        assert merged.primary_source == BUS, text
        assert _names(merged.actors) == ["甲子"], text


def test_anonymous_list_is_not_the_primary_and_does_not_vote() -> None:
    merged = merge_actor_lists(
        [
            (PRESTIGE, _list("N・Yさん")),
            (AVWIKI, _list("矢野乃々華")),
            (LIB, _list("矢野乃々華")),
            (DB, _list("矢野乃々華")),
        ]
    )
    assert merged.primary_source == AVWIKI
    assert _names(merged.actors) == ["矢野乃々華"]


def test_mixed_list_with_a_real_name_is_kept() -> None:
    merged = merge_actor_lists([(PRESTIGE, [_raw("素人4名"), _raw("甲子")]), (BUS, _list("甲子"))])
    assert merged.primary_source == PRESTIGE


def test_all_nameless_sources_still_return_something() -> None:
    merged = merge_actor_lists([(PRESTIGE, [_raw("素人4名")])])
    assert merged.primary_source == PRESTIGE


# ---------------------------------------------------------------- 改名配对


def test_rename_pairing_still_drops_the_renamed_person() -> None:
    merged = merge_actor_lists(
        [(DB, _list("甲子", "旧名乙")), (LIB, _list("甲子", "新名丙")), (AVBASE, _list("甲子", "新名丙"))]
    )
    assert _names(merged.actors) == ["甲子", "旧名乙"]


def test_two_people_listed_together_are_not_a_rename() -> None:
    # 一份名单同时列了「主选独有的人」与「候选」: 候选不是改名, 三个组都给了他就补入.
    merged = merge_actor_lists(
        [
            (DB, _list("甲子", "月島さくら")),
            (AVBASE, _list("甲子", "乙アリス")),
            (LIB, _list("甲子", "乙アリス")),
            (AVWIKI, _list("甲子", "月島さくら", "乙アリス")),
        ]
    )
    assert _names(merged.actors) == ["甲子", "月島さくら", "乙アリス"]


def test_known_entity_with_two_groups_replaces_a_single_site_name() -> None:
    # DVDES-940: 只有 javdb 一站列了陌生名字, 库里已知的人被 javlibrary 与 avbase 两个独立站 (用不同别名) 列在同一位置: 换上已知的人,
    # 被换掉的单站名字交人工 (记在 ``replaced``), 不留在名单里, 也不悄悄消失.
    identity = {"舞川セナ": ActorEntity(ids=frozenset({7})), "川瀬麻衣": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    names = _names(merged.actors)
    assert len(names) == 2 and names[0] == "甲子" and names[1] in {"舞川セナ", "川瀬麻衣"}
    assert [(r.name, r.written, r.groups) for r in merged.replaced] == [("月島杏奈", {DB: "月島杏奈"}, (DB,))]
    assert merged.replaced[0].replaced_by in {"舞川セナ", "川瀬麻衣"}


def test_known_entity_with_one_group_does_not_replace_a_single_site_name() -> None:
    # 单站对单站 (库里已知的人只有一个站列了): 谁对都定不下, 不换; 名单照旧, 另一人不进名单.
    identity = {"舞川セナ": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists([(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ"))], identity)
    assert _names(merged.actors) == ["甲子", "月島杏奈"] and merged.replaced == []


def test_known_single_site_name_is_not_replaced() -> None:
    # 被换的人库里查得到 (已知实体): 不当作单站误写, 不换.
    identity = {
        "舞川セナ": ActorEntity(ids=frozenset({7})),
        "川瀬麻衣": ActorEntity(ids=frozenset({7})),
        "月島杏奈": ActorEntity(ids=frozenset({9})),
    }
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert merged.replaced == [] and "月島杏奈" in _names(merged.actors)


def test_two_people_in_one_list_are_never_replaced() -> None:
    # CLUB-656: 同一份名单同时列了「单站名字」与「库里已知的人」: 两个人, 不换.
    identity = {"舞川セナ": ActorEntity(ids=frozenset({7})), "川瀬麻衣": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists(
        [
            (DB, _list("甲子", "月島杏奈")),
            (LIB, _list("甲子", "舞川セナ")),
            (AVBASE, _list("甲子", "川瀬麻衣")),
            (AVWIKI, _list("甲子", "月島杏奈", "舞川セナ")),
        ],
        identity,
    )
    assert merged.replaced == [] and "月島杏奈" in _names(merged.actors)


def test_old_nfo_does_not_count_as_a_group_for_the_lost_name() -> None:
    # 被换的名字旧 NFO 也写了: 旧 NFO 不是独立来源, 仍算单站.
    identity = {"舞川セナ": ActorEntity(ids=frozenset({7})), "川瀬麻衣": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists(
        [
            (DB, _list("甲子", "月島杏奈")),
            (LIB, _list("甲子", "舞川セナ")),
            (AVBASE, _list("甲子", "川瀬麻衣")),
            ("local_nfo", _list("甲子", "月島杏奈")),
        ],
        identity,
    )
    assert [r.name for r in merged.replaced] == ["月島杏奈"]


def test_known_entity_is_still_a_rename_when_the_lost_person_has_two_groups() -> None:
    identity = {"新名丙": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists(
        [
            (DB, _list("甲子", "旧名乙")),
            (AVWIKI, _list("甲子", "旧名乙")),
            (LIB, _list("甲子", "新名丙")),
            (AVBASE, _list("甲子", "新名丙")),
        ],
        identity,
    )
    assert _names(merged.actors) == ["甲子", "旧名乙"]


_REPLACE_IDENTITY = {"舞川セナ": ActorEntity(ids=frozenset({7})), "川瀬麻衣": ActorEntity(ids=frozenset({7}))}


def test_name_listed_by_an_official_source_is_not_replaced() -> None:
    # 被换的人官方名单列了: 官方名单对账会把他补回来, 不换 (免得两人都在又多一条待审)
    merged = merge_actor_lists(
        [
            (PRESTIGE, _list("甲子", "月島杏奈")),
            (LIB, _list("甲子", "舞川セナ")),
            (AVBASE, _list("甲子", "川瀬麻衣")),
        ],
        _REPLACE_IDENTITY,
    )
    assert merged.replaced == [] and "月島杏奈" in _names(merged.actors)


def test_placeholder_entity_of_the_lost_name_still_counts_as_unknown() -> None:
    # 被换的名字写进库后有占位实体 (没资料、只出演本片): 当作查不到, 仍换
    identity = {**_REPLACE_IDENTITY, "月島杏奈": ActorEntity(ids=frozenset({9}), placeholder=True)}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert [r.name for r in merged.replaced] == ["月島杏奈"]


def test_profiled_entity_known_only_from_this_film_is_still_replaced() -> None:
    # DVDES-940: 系统按本片的错名单给「月島杏奈」建了档、刮了资料 (不是占位), 但库里只有本片列她, 作品表也没有本片: 照样换
    identity = {**_REPLACE_IDENTITY, "月島杏奈": ActorEntity(ids=frozenset({9}), lone=True)}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert [r.name for r in merged.replaced] == ["月島杏奈"]
    assert "月島杏奈" not in _names(merged.actors)


def test_lone_entity_with_this_film_on_her_own_page_is_kept() -> None:
    # 她本人的演员页作品表列了本片: 有本片证据, 不换
    identity = {
        **_REPLACE_IDENTITY,
        "月島杏奈": ActorEntity(ids=frozenset({9}), lone=True, film_pages=("avbase",)),
    }
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert merged.replaced == [] and "月島杏奈" in _names(merged.actors)


def test_entity_with_other_library_films_is_kept() -> None:
    identity = {**_REPLACE_IDENTITY, "月島杏奈": ActorEntity(ids=frozenset({9}))}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert merged.replaced == [] and "月島杏奈" in _names(merged.actors)


def test_placeholder_candidate_is_not_a_known_entity() -> None:
    identity = {k: ActorEntity(ids=frozenset({7}), placeholder=True) for k in _REPLACE_IDENTITY}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    assert merged.replaced == []


def test_short_single_site_name_is_widened_to_the_full_name_two_groups_write() -> None:
    """SGA-125 型: 一个站点组只写短名「ほのか」(演员库里多个实体都有这个别名), 两个别的独立站点组都写「辻井ほのか」: 换成全名写法."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
    from amane.crawlers.models import FilmActor

    short, full = "ほのか", "辻井ほのか"
    identity = {short: ActorEntity(ambiguous=True), full: ActorEntity(ids=frozenset({52}))}
    merged = merge_actor_lists(
        [
            ("prestige", [FilmActor(name=short)]),
            ("avbase", [FilmActor(name=full)]),
            ("avwiki", [FilmActor(name=full)]),
        ],
        identity,
    )
    assert [a.name for a in merged.actors] == [full]
    assert merged.replaced == []
    only_one = merge_actor_lists(
        [("prestige", [FilmActor(name=short)]), ("avbase", [FilmActor(name=full)])],
        identity,
    )
    assert [a.name for a in only_one.actors] == [short]


def test_official_writing_of_one_entity_against_ambiguous_majority_goes_to_review() -> None:
    """SBNS-012: DMM 写「白坂百合」(只对应实体 #2), 三个独立组写「白坂ゆり」(实体 #1 的展示名, 也是 #2 的别名), 两个实体都没有本片证据:
    不挂到 DMM 写法的实体上, 名单写多数写法, 记指认待审."""
    identity = {
        "白坂百合": ActorEntity(ids=frozenset({2}), candidates=frozenset({2})),
        "白坂ゆり": ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
    }
    merged = merge_actor_lists(
        [
            ("dmm", _list("甲子", "白坂百合")),
            (DB, _list("甲子", "白坂ゆり")),
            (LIB, _list("甲子", "白坂ゆり")),
            ("nagae", _list("甲子", "白坂ゆり")),
        ],
        identity,
    )
    assert _names(merged.actors) == ["甲子", "白坂ゆり"]
    assert [u.name for u in merged.unsettled] == ["白坂ゆり"]
    assert merged.unsettled[0].candidates == frozenset({1, 2})


def test_official_writing_with_film_evidence_is_kept() -> None:
    identity = {
        "白坂百合": ActorEntity(ids=frozenset({2}), candidates=frozenset({2}), film_pages=("avbase",)),
        "白坂ゆり": ActorEntity(ambiguous=True, candidates=frozenset({1, 2})),
    }
    merged = merge_actor_lists(
        [("dmm", _list("甲子", "白坂百合")), (DB, _list("甲子", "白坂ゆり")), (LIB, _list("甲子", "白坂ゆり"))],
        identity,
    )
    assert _names(merged.actors) == ["甲子", "白坂百合"]
    assert merged.unsettled == []
