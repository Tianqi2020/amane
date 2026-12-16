"""片库只留女演员 (用户 2026-12-16 定): 标了男的人 (各来源 / 演员库实体) 从合成名单剔除, 性别未知的保留, 旧 NFO 并集也一样."""

from amane.aggregate.actor_merge import ActorEntity, drop_male_actors, merge_actor_lists
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender

M, F, U = ActorGender.MALE, ActorGender.FEMALE, ActorGender.UNKNOWN


def _src(**sources: list[tuple[str, ActorGender]]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n, gender=g) for n, g in items]) for key, items in sources.items()]


def _filtered(sources, identity=None):
    merged = merge_actor_lists(sources, identity)
    return merged, drop_male_actors(merged, sources, identity)


def test_male_marked_by_the_primary_source_is_dropped() -> None:
    merged, males = _filtered(_src(javdb=[("甲", F), ("男一", M), ("丙", U)]))
    assert [a.name for a in merged.actors] == ["甲", "丙"] and males == ["男一"]
    assert [a.name for a in merged.primary_actors] == ["甲", "丙"]


def test_male_marked_by_another_source_or_the_library_is_dropped() -> None:
    sources = _src(dmm=[("甲", F), ("乙", U)], javdb=[("甲", F), ("乙", M)])
    assert _filtered(sources)[1] == ["乙"]
    library = {"丙": ActorEntity(gender=M)}
    merged, males = _filtered(_src(dmm=[("甲", F), ("丙", U)]), library)
    assert [a.name for a in merged.actors] == ["甲"] and males == ["丙"]


def test_unknown_gender_is_kept() -> None:
    merged, males = _filtered(_src(dmm=[("甲", U), ("乙", U)]))
    assert [a.name for a in merged.actors] == ["甲", "乙"] and males == []


def test_legacy_nfo_union_goes_through_the_same_filter() -> None:
    # 旧 NFO (链上第一个) 的名单里有 javdb 标了男的人: 同样剔除; 没标男的旧 NFO 人照旧保留
    sources = _src(
        local_nfo=[("甲", U), ("男二", U), ("丙", U)], javdb=[("甲", F), ("男二", M)], javbus=[("甲", F), ("男二", M)]
    )
    merged, males = _filtered(sources)
    assert [a.name for a in merged.actors] == ["甲", "丙"] and males == ["男二"]


def test_a_list_with_only_males_is_kept_not_emptied() -> None:
    merged, males = _filtered(_src(javdb=[("男一", M), ("男二", M)]))
    assert males == [] and [a.name for a in merged.actors] == ["男一", "男二"]
