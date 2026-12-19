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


def test_known_entity_is_not_paired_with_a_single_site_name() -> None:
    # 库里已知的人 (两站用不同别名写出) 与只有 javdb 一站给的陌生名字不配对.
    identity = {"舞川セナ": ActorEntity(ids=frozenset({7})), "川瀬麻衣": ActorEntity(ids=frozenset({7}))}
    merged = merge_actor_lists(
        [(DB, _list("甲子", "月島杏奈")), (LIB, _list("甲子", "舞川セナ")), (AVBASE, _list("甲子", "川瀬麻衣"))],
        identity,
    )
    names = _names(merged.actors)
    assert names[:2] == ["甲子", "月島杏奈"] and len(names) == 3 and names[2] in {"舞川セナ", "川瀬麻衣"}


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
