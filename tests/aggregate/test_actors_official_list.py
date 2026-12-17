"""演员名单合成: 官方来源 (dmm / r18dev 一组, 或片商官网) 有名单时, 只有聚合站列的人要两个独立的非官方站点组才补入, 旧 NFO 的票不算
(用户 2026-12-15 定; REAL-923: dmm、r18dev、avbase、avwiki、javlibrary 都只列 木下ひまり, javbus 与旧 NFO 多列 那々未)."""

from amane.aggregate.actor_merge import merge_actor_lists
from amane.crawlers.models import FilmActor
from amane.enums import ActorGender


def _lists(**sources: list[str]) -> list[tuple[str, list[FilmActor]]]:
    return [(key, [FilmActor(name=n) for n in names]) for key, names in sources.items()]


def _names(sources: list[tuple[str, list[FilmActor]]]) -> list[str]:
    return [a.name for a in merge_actor_lists(sources).actors]


def test_real_923_javbus_and_legacy_nfo_do_not_add_a_person_the_official_list_lacks() -> None:
    sources = _lists(
        dmm=["木下ひまり"],
        r18dev=["木下ひまり"],
        avbase=["木下ひまり"],
        avwiki=["木下ひまり"],
        javlibrary=["木下ひまり"],
        javbus=["那々未", "花沢ひまり"],
        local_nfo=["那々未", "木下ひまり"],
    )
    assert _names(sources) == ["木下ひまり"]


def test_legacy_nfo_does_not_count_as_the_second_group_when_an_official_list_exists() -> None:
    # 官方 [甲, 丙]; javbus 与旧 NFO 都多列 乙: 旧 NFO 不是独立来源, 不够.
    sources = _lists(official=["甲", "丙"], javbus=["甲", "丙", "乙"], local_nfo=["甲", "丙", "乙"])
    assert _names(sources) == ["甲", "丙"]


def test_legacy_nfo_as_a_superset_is_not_enough_when_an_official_list_exists() -> None:
    sources = _lists(dmm=["甲"], javbus=["甲", "乙"], local_nfo=["甲", "乙"])
    assert _names(sources) == ["甲"]


def test_two_independent_unofficial_groups_still_add_the_person() -> None:
    sources = _lists(dmm=["甲"], javbus=["甲", "乙"], javdb=["甲", "乙"])
    assert _names(sources) == ["甲", "乙"]
    cross = _lists(official=["甲", "丙"], javbus=["甲", "丙", "乙"], javdb=["甲", "丙", "乙"])
    assert _names(cross) == ["甲", "丙", "乙"]


def test_a_person_the_official_site_lists_is_added_with_one_more_group() -> None:
    # 乙是片商官网列的 (官方组), 再加 javbus 一组, 与以前一样 (两个独立站点组).
    sources = _lists(dmm=["甲"], official=["甲", "乙"], javbus=["甲", "乙"])
    assert _names(sources) == ["甲", "乙"]


def test_a_bracketed_old_name_is_the_same_person_not_an_extra() -> None:
    sources = _lists(
        dmm=["木下ひまり"],
        javbus=["木下ひまり（花沢ひまり）"],
        javdb=["花沢ひまり"],
        local_nfo=["花沢ひまり"],
    )
    assert _names(sources) == ["木下ひまり"]


def test_without_an_official_list_the_old_two_group_rule_stays() -> None:
    # 没有官方名单: 范围不变, 两个聚合站 (含旧 NFO 在链上时) 照旧.
    sources = _lists(javlibrary=["甲"], javbus=["甲", "乙"], javdb=["甲", "乙"])
    assert _names(sources) == ["甲", "乙"]
    with_nfo = _lists(javlibrary=["甲", "丙"], javbus=["甲", "丙", "乙"], local_nfo=["甲", "丙", "乙"])
    assert _names(with_nfo) == ["甲", "丙", "乙"]


def test_male_actors_are_still_not_added() -> None:
    male = FilmActor(name="男優甲", gender=ActorGender.MALE)
    sources = [
        ("dmm", [FilmActor(name="甲")]),
        ("javbus", [FilmActor(name="甲"), male]),
        ("javdb", [FilmActor(name="甲"), male]),
    ]
    assert [a.name for a in merge_actor_lists(sources).actors] == ["甲"]
