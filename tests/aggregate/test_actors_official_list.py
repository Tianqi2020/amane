"""演员名单合成: 官方来源 (dmm / r18dev 一组, 或片商官网) 有名单时, 只有聚合站列的人要两个独立的非官方站点组才补入, 旧 NFO 的票不算
(用户 2026-12-15 定; REAL-923: dmm、r18dev、avbase、avwiki、javlibrary 都只列 木下ひまり, javbus 与旧 NFO 多列 那々未)."""

from collections import defaultdict
from collections.abc import Collection

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import ActorEntity, library_linked, merge_actor_lists
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender
from amane.handlers.conflict_rules import load_actor_identity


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


# (fork) 官方写法顶替歧义名 (SBNS-012)

_SHIRASAKA = {
    "白坂ゆり": ActorEntity(ambiguous=True, candidates=frozenset({2043, 3215})),
    "白坂百合": ActorEntity(ids=frozenset({3215})),
    "赤坂まり": ActorEntity(ids=frozenset({2043})),
    "佐伯春菜": ActorEntity(ids=frozenset({2042})),
    "平山加奈": ActorEntity(ids=frozenset({2042})),
}


@pytest.mark.parametrize(
    ("a", "b", "linked"),
    [
        ("白坂ゆり", "白坂百合", True),  # 歧义名的候选里有对方的实体
        ("白坂百合", "白坂ゆり", True),
        ("白坂百合（しらさかゆり）", "白坂ゆり", True),  # 括号写法也认
        ("白坂ゆり", "赤坂まり", True),
        ("白坂ゆり", "佐伯春菜", False),  # 候选里没有对方
        ("平山加奈", "佐伯春菜", False),  # 都不歧义: 同一实体由 ``_Matcher`` 认, 这里不管
        ("白坂ゆり", "没见过的名字", False),
        ("", "白坂百合", False),
    ],
)
def test_library_linked(a: str, b: str, linked: bool) -> None:
    assert library_linked(_SHIRASAKA)(a, b) is linked


class _Crawler:
    def __init__(self, names: list[str]) -> None:
        self.meta = MediaMetadata(
            number="SBNS-012", title="t", actors=[FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]
        )

    async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata | None:
        return self.meta


@pytest.mark.asyncio
async def test_engine_official_spelling_replaces_the_ambiguous_name_in_its_slot() -> None:
    """SBNS-012: 片商官网写 白坂ゆり (演员库里是另一位的展示名、又是 白坂百合 的别名), dmm 官方栏写 白坂百合: 一个人, 不挂两次."""
    crawlers = {
        "javbus": _Crawler(["ほのか優", "平山加奈", "白坂ゆり", "結衣"]),
        "javdb": _Crawler(["ほのか優", "白坂ゆり", "結衣", "平山加奈"]),
        "javlibrary": _Crawler(["結衣", "白坂ゆり", "ほのか優"]),
        "dmm": _Crawler(["ほのか優", "結衣（結衣美沙）", "平山加奈", "白坂百合"]),
    }

    async def identity(names: Collection[str]) -> dict[str, ActorEntity]:
        return {n: _SHIRASAKA[n] for n in names if n in _SHIRASAKA}

    result = await aggregate(
        SearchQuery("SBNS-012"),
        crawlers,
        defaultdict(lambda: ["javbus", "javdb", "javlibrary", "dmm"]),
        load_actor_identity=identity,
        official_cast_min_groups=3,
    )
    assert [a.name for a in result.metadata.actors] == ["ほのか優", "平山加奈", "白坂百合", "結衣"]
    assert result.metadata.item_sources["actors"]["白坂百合"] == "dmm"


class _IdentityRepo:
    async def actor_entities_with_ambiguity(
        self, names: Collection[str]
    ) -> dict[str, tuple[frozenset[int], ActorGender, bool]]:
        return {
            "白坂ゆり": (frozenset(), ActorGender.FEMALE, True),
            "白坂百合": (frozenset({3215}), ActorGender.FEMALE, False),
        }

    async def actor_gender_confirmed_names(self, names: Collection[str]) -> frozenset[str]:
        return frozenset()

    async def actor_performer_flags(self, ids: Collection[int]) -> dict[int, object]:
        return {}

    async def actor_name_candidates(self, name: str) -> list[tuple[int, str]]:
        return [(2043, "白坂ゆり"), (3215, "白坂百合")] if name == "白坂ゆり" else []

    async def get_actor_name_holders(self, names: Collection[str]) -> dict[str, dict[int, str]]:
        return {"白坂ゆり": {2043: "白坂ゆり", 3215: "白坂百合"}} if "白坂ゆり" in names else {}

    async def established_actor_ids(self, ids: Collection[int], exclude: int | None) -> set[int]:
        return set()

    async def placeholder_actor_ids(self, ids: Collection[int], exclude: int | None) -> set[int]:
        return set()

    async def lone_actor_ids(self, ids: Collection[int], exclude: int | None) -> set[int]:
        return set()


@pytest.mark.asyncio
async def test_identity_loader_keeps_the_candidates_of_an_ambiguous_name() -> None:
    """同名异人给全部候选实体、不给 ids; 只命中一个实体的, 候选就是它自己 (``ActorEntity.candidates``)."""
    found = await load_actor_identity(_IdentityRepo(), ["白坂ゆり", "白坂百合"])
    assert found["白坂ゆり"].ids == frozenset() and found["白坂ゆり"].candidates == {2043, 3215}
    assert found["白坂百合"].ids == {3215} and found["白坂百合"].candidates == {3215}
