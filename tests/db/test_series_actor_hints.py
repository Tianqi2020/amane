"""系列补全的推测演员: 两个以上站点组一致才取, 只有一个站点组有线索时取那一组的, 各说各的不给; 现算不落库."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text

from amane.crawlers.models import SeriesWork
from amane.db.models import Actor
from amane.db.repos.series_actor_hints import ActorHint, FilmListing, WorkActorHints, hinted_actors
from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _listed(
    actor: str, sources: str, number: str = "ABC-001", gender: ActorGender = ActorGender.FEMALE
) -> list[FilmListing]:
    return [FilmListing(actor, gender, source, number) for source in sources.split()]


def _hints(*, agreed: bool, **actors: str) -> WorkActorHints:
    return WorkActorHints(actors=[ActorHint(name, sites.split()) for name, sites in actors.items()], agreed=agreed)


@pytest.mark.parametrize(
    ("numbers", "listings", "expected"),
    [
        pytest.param(
            ["ABC-001"],
            [*_listed("甲", "sougouwiki"), *_listed("甲", "javdb", "abc001")],
            {"ABC-001": _hints(agreed=True, 甲="javdb sougouwiki")},
            id="two-sites-folded",
        ),
        # 有两站一致的人时, 只有单站列的人不带上.
        pytest.param(
            ["ABC-001"],
            [*_listed("甲", "sougouwiki javdb"), *_listed("乙", "avbase")],
            {"ABC-001": _hints(agreed=True, 甲="javdb sougouwiki")},
            id="agreed-drops-single",
        ),
        pytest.param(
            ["ABC-001"],
            [*_listed("乙", "sougouwiki"), *_listed("甲", "sougouwiki")],
            {"ABC-001": _hints(agreed=False, 乙="sougouwiki", 甲="sougouwiki")},
            id="only-one-site",
        ),
        # dmm 与 r18dev 同源, 合起来只算一个站; 同一站的两个语言节点也是.
        pytest.param(
            ["ABC-001"],
            _listed("甲", "dmm r18dev"),
            {"ABC-001": _hints(agreed=False, 甲="dmm r18dev")},
            id="same-group",
        ),
        pytest.param(
            ["ABC-001"],
            _listed("甲", "wikipedia:ja wikipedia:en"),
            {"ABC-001": _hints(agreed=False, 甲="wikipedia")},
            id="same-site-two-languages",
        ),
        # 几个站各列各的人, 没有两站一致: 不猜.
        pytest.param(["ABC-001"], [*_listed("甲", "sougouwiki"), *_listed("乙", "javdb")], {}, id="sites-disagree"),
        # 男演员不算, 也不算作「另一个站有线索」.
        pytest.param(
            ["ABC-001"],
            [*_listed("丙", "sougouwiki javdb", gender=ActorGender.MALE), *_listed("甲", "avbase")],
            {"ABC-001": _hints(agreed=False, 甲="avbase")},
            id="male-ignored",
        ),
        # 「错号（正号）」两个都算; 括号里的备注不算番号.
        pytest.param(
            ["ABC-002", "ABC-003"],
            [
                *_listed("甲", "sougouwiki", "ABC-020（ABC-002）"),
                *_listed("甲", "avbase", "ABC-002"),
                *_listed("乙", "sougouwiki", "ABC-030（备注）"),
            ],
            {"ABC-002": _hints(agreed=True, 甲="avbase sougouwiki")},
            id="bracketed-correction",
        ),
        # 列出的站多的在前, 同样多按名字; 番号列表里同一部的两种写法都给.
        pytest.param(
            ["ABC-001", "abc001"],
            [
                *_listed("戊", "sougouwiki javdb"),
                *_listed("丁", "sougouwiki javdb avbase"),
                *_listed("丙", "javdb avbase"),
            ],
            dict.fromkeys(
                ["ABC-001", "abc001"],
                _hints(agreed=True, 丁="avbase javdb sougouwiki", 丙="avbase javdb", 戊="javdb sougouwiki"),
            ),
            id="order",
        ),
        pytest.param(["ABC-009"], _listed("甲", "sougouwiki javdb"), {}, id="other-number"),
        pytest.param([], _listed("甲", "sougouwiki javdb"), {}, id="no-numbers"),
    ],
)
def test_hinted_actors(numbers: list[str], listings: list[FilmListing], expected: dict[str, WorkActorHints]) -> None:
    assert hinted_actors(numbers, listings) == expected


def _works(*numbers: str, **marks: Any) -> dict[str, Any]:
    return {"film_numbers": list(numbers), **marks}


async def _catalog(repo: Repository, works: list[SeriesWork]) -> int:
    await repo.upsert_metadata("SEED-001", series="系列甲")
    [ref] = await repo.list_series_without_catalog()
    catalog = await repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None
    await repo.apply_series_works(catalog.id, works)
    return catalog.id


async def _add_actors(repo: Repository, *actors: Actor) -> None:
    async with repo._write_session() as session:
        session.add_all(actors)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_series_actor_hints_reads_usable_snapshots(repo: Repository) -> None:
    """一览给了演员的不查; 旧数据与身份排除的快照不算 (只留记录的身份标记照算); 坏快照跳过不报错."""
    catalog_id = await _catalog(
        repo,
        [SeriesWork(number=f"ABC-00{i}") for i in (1, 3, 4, 5)] + [SeriesWork(number="ABC-002", actors=["一览的人"])],
    )
    await _add_actors(
        repo,
        Actor(name="甲", raw={"sougouwiki": _works("ABC-001", "ABC-002"), "javdb": _works("abc-001", "ABC-002")}),
        Actor(name="乙", raw={"sougouwiki": _works("ABC-003"), "javdb": _works("ABC-003", _stale=None)}),
        Actor(name="丙", raw={"sougouwiki": _works("ABC-004", _identity={"state": "excluded"})}),
        Actor(
            name="丁",
            raw={"sougouwiki": _works("ABC-005", _identity={"state": "released"}), "avbase": _works("ABC-005")},
        ),
        Actor(name="男", gender=ActorGender.MALE, raw={"avbase": _works("ABC-004"), "javdb": _works("ABC-004")}),
        Actor(name="坏快照"),
        Actor(name="坏数据"),
    )
    # 类型不对的内容只能绕过模型写: 整份不是 JSON; 作品表是数字、快照是字符串、作品表里夹着空值.
    broken = {
        "坏数据": "{oops",
        "坏快照": json.dumps(
            {"sougouwiki": {"film_numbers": 3}, "javdb": "oops", "avbase": {"film_numbers": [None, "ABC-004"]}}
        ),
    }
    async with repo._write_session() as session:
        conn = await session.connection()
        for name, raw in broken.items():
            await conn.execute(text("UPDATE actors SET raw = :raw WHERE name = :name"), {"raw": raw, "name": name})
        await session.commit()

    assert await repo.series_actor_hints(catalog_id) == {
        "ABC-001": _hints(agreed=True, 甲="javdb sougouwiki"),
        "ABC-003": _hints(agreed=False, 乙="sougouwiki"),
        "ABC-004": _hints(agreed=False, 坏快照="avbase"),
        "ABC-005": _hints(agreed=True, 丁="avbase sougouwiki"),
    }
