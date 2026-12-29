"""(fork) 只写名不写姓的演员署名: 判定、身份比对不算冲突、官方名单不算齐全、两个完整演员表来源一致时换全名."""

from __future__ import annotations

from typing import ClassVar

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.costar_gate import official_cast_settled, upgrade_given_cast
from amane.aggregate.given_name import given_fits, given_only, is_given_name
from amane.aggregate.identity import (
    Dimension,
    actor_entity_scope,
    build_views,
    compare_views,
    person_name_keys,
)
from amane.aggregate.official_cast import FilmOfficialView, decide_official_name
from amane.crawlers.models import FilmActor, MediaMetadata
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, SGW, _dmm, _names, _run
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, _film

GIVEN, FULL, OTHER = "ほのか", "辻井ほのか", "椎名そら"
PSEUDONYM, REAL = "えりか", "乙葉ののか"
SHARED = ActorEntity(ambiguous=True, candidates=frozenset({1, 2, 3}))


def _f(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        pytest.param("ほのか", True, id="平假名名"),
        pytest.param("リカ", True, id="片假名名"),
        pytest.param("MINAMI", True, id="拉丁字母一个词"),
        pytest.param("ほのか（仮）", True, id="括号里是注记"),
        pytest.param("辻井ほのか", False, id="有姓 (汉字)"),
        pytest.param("あいだあすか", False, id="假名超过上限"),
        pytest.param("つくし（大沢つくし）", False, id="括号里写了全名"),
        pytest.param("Yua Mikami", False, id="拉丁字母两个词"),
        pytest.param("", False, id="空"),
    ],
)
def test_is_given_name(name: str, expected: bool) -> None:
    assert is_given_name(name) is expected


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        pytest.param([GIVEN], True, id="只写名"),
        pytest.param([GIVEN, FULL], False, id="混了全名"),
        pytest.param([], False, id="空名单"),
    ],
)
def test_given_only(names: list[str], expected: bool) -> None:
    assert given_only(names) is expected


@pytest.mark.parametrize(
    ("given", "full", "full_ids", "entities", "expected"),
    [
        pytest.param(GIVEN, FULL, frozenset(), None, True, id="全名以它结尾"),
        pytest.param("りか", "逢見リカ", frozenset(), None, True, id="假名归一后结尾"),
        pytest.param(GIVEN, GIVEN, frozenset(), None, False, id="一样长不算全名"),
        pytest.param(PSEUDONYM, REAL, frozenset({2}), {PSEUDONYM: SHARED}, True, id="演员库里可能指的人之一"),
        pytest.param(PSEUDONYM, REAL, frozenset({9}), {PSEUDONYM: SHARED}, False, id="不在可能的人里"),
        pytest.param(PSEUDONYM, REAL, frozenset(), None, False, id="对不上"),
    ],
)
def test_given_fits(
    given: str, full: str, full_ids: frozenset[int], entities: dict[str, ActorEntity] | None, expected: bool
) -> None:
    assert given_fits([given], person_name_keys(given), person_name_keys(full), full_ids, entities) is expected


def _views(a: list[str], b: list[str]):
    return build_views(
        [
            ("prestige", MediaMetadata(number="ABC-001", release="2020-01-01", actors=a)),  # type: ignore[arg-type]
            ("avwiki", MediaMetadata(number="ABC-001", release="2020-01-01", actors=b)),  # type: ignore[arg-type]
        ]
    )


@pytest.mark.parametrize(
    ("official", "other", "entities", "agree", "conflict"),
    [
        pytest.param([GIVEN], [FULL], {}, True, False, id="名对上全名: 一致"),
        pytest.param([PSEUDONYM], [REAL], {}, False, False, id="化名对不上: 不算冲突"),
        pytest.param(
            [PSEUDONYM],
            [REAL],
            {PSEUDONYM: SHARED, REAL: ActorEntity(ids=frozenset({3}))},
            True,
            False,
            id="演员库认出",
        ),
        pytest.param([FULL], [OTHER], {}, False, True, id="两个全名不同: 仍是冲突"),
        pytest.param([REAL], [PSEUDONYM], {}, False, False, id="只写名的在另一边也一样"),
    ],
)
def test_compare_actors_with_given_names(
    official: list[str], other: list[str], entities: dict[str, ActorEntity], agree: bool, conflict: bool
) -> None:
    with actor_entity_scope(entities):
        pair = compare_views(*_views(official, other))
    assert (Dimension.ACTORS in pair.agree) is agree
    assert (Dimension.ACTORS in pair.conflict) is conflict


@pytest.mark.parametrize(
    ("front", "expected"),
    [
        pytest.param([("prestige", _f(GIVEN)), ("javdb", _f(GIVEN))], False, id="官网只写名: 不算齐全"),
        pytest.param([("prestige", _f(FULL)), ("javdb", _f(FULL))], True, id="官网写全名且另一组印证: 齐全"),
        pytest.param([("prestige", _f(FULL))], False, id="只有官网一份名单: 不算齐全"),
    ],
)
def test_official_given_names_are_not_settled(front: list[tuple[str, list[FilmActor]]], expected: bool) -> None:
    current = front[0][1]
    assert official_cast_settled(front, current, {}) is expected


MALE = FilmActor(name="男優甲", gender=ActorGender.MALE)


@pytest.mark.parametrize(
    ("current", "lists", "expected"),
    [
        pytest.param(_f(GIVEN), [("avwiki", _f(FULL)), ("avbase", _f(FULL))], [FULL], id="一人: 换全名"),
        pytest.param(_f(PSEUDONYM), [("avwiki", _f(REAL)), ("avbase", _f(REAL))], [REAL], id="化名一人也换"),
        pytest.param(
            _f("みつき", "ひかる"),
            [("avwiki", _f("皆月ひかる", "渚みつき")), ("avbase", _f("渚みつき", "皆月ひかる"))],
            ["渚みつき", "皆月ひかる"],
            id="多人按名配对",
        ),
        pytest.param(
            [*_f(GIVEN), MALE],
            [("avwiki", _f(FULL)), ("avbase", _f(FULL))],
            [FULL, "男優甲"],
            id="男优原样",
        ),
        pytest.param(
            _f("りか"),
            [("avwiki", _f("逢見リカ")), ("avbase", _f("逢見りか"))],
            ["逢見リカ"],
            id="假名写法不同仍算一致",
        ),
        pytest.param(_f(GIVEN), [("avwiki", _f(FULL)), ("avbase", _f(OTHER))], None, id="两站不一致"),
        pytest.param(_f(GIVEN), [("avwiki", _f(FULL)), ("avwiki:ja", _f(FULL))], None, id="同一站点组"),
        pytest.param(_f(GIVEN), [("avwiki", _f(FULL))], None, id="只有一站"),
        pytest.param(_f(GIVEN), [("avwiki", _f(FULL, OTHER)), ("avbase", _f(FULL, OTHER))], None, id="人数不同"),
        pytest.param(
            _f("みつき", "ひかる"),
            [("avwiki", _f(REAL, OTHER)), ("avbase", _f(REAL, OTHER))],
            None,
            id="多人配不上",
        ),
        pytest.param(_f(FULL), [("avwiki", _f(OTHER)), ("avbase", _f(OTHER))], None, id="当前已是全名"),
        pytest.param(_f(GIVEN), [("avwiki", _f("ゆり")), ("avbase", _f("ゆり"))], None, id="来源也只写名"),
    ],
)
def test_upgrade_given_cast(
    current: list[FilmActor], lists: list[tuple[str, list[FilmActor]]], expected: list[str] | None
) -> None:
    upgraded = upgrade_given_cast(current, lists, {})
    if expected is None:
        assert upgraded is None
        return
    assert upgraded is not None
    actors, keys = upgraded
    assert [a.name for a in actors] == expected
    assert keys == (lists[0][0], lists[1][0])


class TestEngine:
    """整条聚合: DMM 只写名 (官方), 其它前两段的站没有名单; 两个完整演员表兜底站给全名."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("avb", "sgw", "expected"),
        [
            pytest.param([FULL], [FULL], [FULL], id="两站一致: 换全名"),
            pytest.param([FULL], [OTHER], [GIVEN], id="两站不一致: 保持官方写法"),
        ],
    )
    async def test_given_official_cast_asks_full_cast_sites(
        self, avb: list[str], sgw: list[str], expected: list[str]
    ) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(GIVEN)),
            DB: MockCrawler(None),
            BUS: MockCrawler(None),
            AVB: MockCrawler(_film(actors=_f(*avb))),
            SGW: MockCrawler(_film(actors=_f(*sgw))),
        }
        result = await _run(crawlers, [AVB, SGW])
        assert all(len(c.fetch_calls) == 1 for k, c in crawlers.items() if k in (AVB, SGW))
        assert _names(result) == expected


@pytest.mark.parametrize(
    ("pid", "expected"),
    [
        pytest.param(None, None, id="没有女优编号: 化名不投票"),
        pytest.param("555", PSEUDONYM, id="带女优编号: 照常投票"),
    ],
)
def test_given_official_credit_does_not_rename_without_actress_id(pid: str | None, expected: str | None) -> None:
    views = [FilmOfficialView(number, ((PSEUDONYM, pid),), frozenset(), frozenset()) for number in ("A-1", "A-2")]
    got = decide_official_name(REAL, [], views)
    assert (got.name if got is not None else None) == expected


class TestCrossEntityUpgrade:
    """用户 12-20 第 18 条 (SGA-157 一类): 只写名的署名换成两站写的全名时, 不能跨到另一个已确认的人."""

    GIVEN, FULL = "みやび", "広瀬みやび"
    LISTS: ClassVar = [("avwiki", _f(FULL)), ("avbase", _f(FULL))]

    def _upgrade(self, given: ActorEntity, target: ActorEntity) -> list[str] | None:
        result = upgrade_given_cast(_f(self.GIVEN), self.LISTS, {self.GIVEN: given, self.FULL: target})
        return None if result is None else [a.name for a in result[0]]

    def test_given_name_held_by_another_established_person_is_not_swapped(self) -> None:
        other = ActorEntity(ids=frozenset({2666}), established=True)
        target = ActorEntity(ids=frozenset({3242}), established=True)
        assert self._upgrade(other, target) is None

    def test_given_name_alias_of_a_thin_entity_is_still_swapped(self) -> None:
        """署名只是某个并不确切的别名 (实体没有足够出演、不是已确认的人): 两站一致的全名照换."""
        thin = ActorEntity(ids=frozenset({2666}), lone=True)
        target = ActorEntity(ids=frozenset({3242}), established=True)
        assert self._upgrade(thin, target) == [self.FULL]

    def test_same_entity_or_unknown_target_is_swapped(self) -> None:
        same = ActorEntity(ids=frozenset({3242}), established=True)
        assert self._upgrade(same, same) == [self.FULL]
        assert self._upgrade(ActorEntity(ids=frozenset({2666}), established=True), ActorEntity()) == [self.FULL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param([FULL], [FULL], id="两站快照一致: 换全名"),
        pytest.param([GIVEN], [GIVEN], id="快照也只写名: 不动"),
    ],
)
async def test_stored_full_cast_lists_sharing_no_name_still_replace_a_given_credit(
    stored: list[str], expected: list[str]
) -> None:
    """(Q290) 前两段两组都只写名、与全名名单一个名字都不共有: 库里快照的两个完整演员表来源照样请来核对."""
    crawlers = {
        DMM: MockCrawler(_dmm(GIVEN)),
        DB: MockCrawler(None),
        BUS: MockCrawler(_film(actors=_f(GIVEN))),
        AVB: MockCrawler(_film(actors=_f(*stored))),
        SGW: MockCrawler(_film(actors=_f(*stored))),
    }
    snapshots = {site: _film(actors=_f(*stored)).model_dump(mode="json") for site in (AVB, SGW)}
    result = await _run(crawlers, [AVB, SGW], cache=snapshots)
    assert _names(result) == expected
