"""``get_actor_film_refs``: 站点结果比对用的影片清单; 只有同一来源快照的同一份出演名单里并列才算「页面那位」的影片 (台账 Q108)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event
from sqlmodel import select

from amane.aggregate.actor_identity import identity_key
from amane.db.models import Actor
from amane.enums import ActorGender
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _ids(repo: Repository) -> dict[str, int]:
    async with repo._session() as session:
        return {a.name: a.id for a in (await session.exec(select(Actor))).all() if a.id is not None}


def _cast(*names: str) -> dict[str, object]:
    return {"actors": [{"name": n} for n in names]}


async def test_films_listed_together_in_one_snapshot_are_excluded(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", actors=["甲"], release="2020-01-01", raw={"dmm": {"title": "标题一"}})
    await repo.upsert_metadata("AAA-002", actors=["甲", "乙"], release="2021-02-02", raw={"dmm": _cast("甲", "乙")})
    ids = await _ids(repo)

    refs = await repo.get_actor_film_refs(ids["甲"])
    assert refs.numbers == {"aaa001", "aaa002"} and refs.dates == ("2020-01-01", "2021-02-02")
    assert match_key("标题一") in refs.title_keys  # 标题取自 raw 各快照的 title

    solo = await repo.get_actor_film_refs(ids["甲"], [ids["乙"]])
    assert solo.numbers == {"aaa001"} and solo.excluded_ids == (ids["乙"],)
    assert not await repo.get_actor_film_refs(9999)


async def test_cast_lists_in_different_snapshots_or_only_the_old_nfo_do_not_count(repo: Repository) -> None:
    """两个名字不在同一份名单里 (不同来源各列一个, 或只在旧 NFO 里并列): 可能是同一人, 不当反证."""
    await repo.upsert_metadata(
        "AAA-001", actors=["甲", "乙"], release="2020-01-01", raw={"dmm": _cast("甲"), "javbus": _cast("乙")}
    )
    await repo.upsert_metadata(
        "AAA-002", actors=["甲", "乙"], release="2020-01-02", raw={"local_nfo": _cast("甲", "乙")}
    )
    ids = await _ids(repo)

    refs = await repo.get_actor_film_refs(ids["甲"], [ids["乙"]])
    assert refs.numbers == {"aaa001", "aaa002"} and not refs.shared_only


async def test_all_films_shared_marks_shared_only(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", actors=["甲", "乙"], release="2020-01-01", raw={"dmm": _cast("甲", "乙")})
    ids = await _ids(repo)

    refs = await repo.get_actor_film_refs(ids["甲"], [ids["乙"]])
    assert refs.shared_only and not refs.numbers


async def test_alias_shared_by_both_does_not_make_a_pair(repo: Repository) -> None:
    """页面那位的名字是该演员的别名: 名单里只列了这一个名字, 不能当成两个人."""
    await repo.upsert_metadata("AAA-001", actors=["甲", "乙"], release="2020-01-01", raw={"dmm": _cast("乙")})
    ids = await _ids(repo)
    await repo.add_actor_alias(ids["甲"], "乙")

    refs = await repo.get_actor_film_refs(ids["甲"], [ids["乙"]])
    assert refs.numbers == {"aaa001"}


async def test_large_library_needs_a_constant_number_of_statements(repo: Repository) -> None:
    """合成 1000 部片: 不读完整 raw, 语句数与片数无关, 标题只取各快照的 title."""
    for i in range(1000):
        await repo.upsert_metadata(
            f"BIG-{i:04d}",
            actors=["甲"],
            release="2020-01-01",
            raw={"dmm": {"title": f"标题{i}", "plot": "x" * 2000}, "javbus": {"title": f"别题{i}"}},
        )
    ids = await _ids(repo)
    statements: list[str] = []

    def count(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = repo._engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        started = time.perf_counter()
        refs = await repo.get_actor_film_refs(ids["甲"], [])
        elapsed = time.perf_counter() - started
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert len(refs.numbers) == 1000 and len(refs.title_keys) >= 2000
    assert len(statements) <= 8  # 与片数无关 (影片侧证据最多读最近 60 部的快照, 一条语句)
    assert not any("plot" in s for s in statements)
    assert elapsed < 5


async def test_solo_dates_skip_films_with_another_actress(repo: Repository) -> None:
    """(fork) ``solo_dates``: 只有她一位非男演员的影片 (男演员不算, 性别未定的算别的女演员)."""
    await repo.upsert_metadata("AAA-001", actors=["甲"], release="2020-01-01")
    await repo.upsert_metadata("AAA-002", actors=["甲", "乙"], release="2021-01-01")
    await repo.upsert_metadata("AAA-003", actors=["甲", "男"], release="2022-01-01")
    await repo.upsert_metadata("AAA-004", actors=["甲", "未定"], release="2023-01-01")
    await repo.upsert_metadata("AAA-005", actors=["甲"], release=None)
    ids = await _ids(repo)
    async with repo._session() as session:
        for name, gender in (("乙", ActorGender.FEMALE), ("男", ActorGender.MALE), ("未定", ActorGender.UNKNOWN)):
            actor = await session.get(Actor, ids[name])
            assert actor is not None
            actor.gender = gender
            session.add(actor)
        await session.commit()

    refs = await repo.get_actor_film_refs(ids["甲"])
    assert refs.dates == ("2020-01-01", "2021-01-01", "2022-01-01", "2023-01-01")
    assert refs.solo_dates == ("2020-01-01", "2022-01-01")  # 没有发行日的片不进窗口
    shared = await repo.get_actor_film_refs(ids["甲"], [ids["乙"]])
    assert shared.solo_dates == ("2020-01-01", "2022-01-01")


@pytest.mark.parametrize(
    ("linked", "listed", "record", "expected"),
    [
        pytest.param(["甲野花子"], ("乙野桃子", "甲野花"), None, [], id="两个名字都不认识"),
        pytest.param(["甲野花子"], ("乙野桃子", "甲野花"), "pending", ["甲野花"], id="一个是转待审的人"),
        pytest.param(["甲野花子"], ("乙野桃子", "甲野花"), "revoked", ["甲野花"], id="一个是用户撤回的人"),
        pytest.param(["甲野花子"], ("乙野桃子",), "pending", ["乙野桃子"], id="只剩她: 可能是另一个写法"),
        pytest.param(["甲野花子"], ("甲野花子", "乙野桃子"), "pending", [], id="名单里已有这位演员"),
    ],
)
async def test_people_set_aside_for_review_stay_known(
    repo: Repository, linked: list[str], listed: tuple[str, ...], record: str | None, expected: list[str]
) -> None:
    """只有参考站列了、转待审的人不是「没认出来的名字」: 不因为她不在名单上, 同片的人就失去影片侧佐证."""
    raw = {"javlibrary": _cast(*listed), "javbus": _cast(*listed)}
    meta = await repo.upsert_metadata("AAA-001", actors=linked, raw=raw)
    assert meta.id is not None
    if record is not None:
        entry = {"name": "乙野桃子", "status": record, "reason": "reference_only", "groups": ["javlibrary"]}
        await repo.replace_costar_records(
            meta.id, [{**entry, "reason": None if record == "revoked" else entry["reason"]}]
        )
    refs = await repo.get_actor_film_refs((await _ids(repo))["甲野花子"])
    assert [key for key, _ in refs.cast_hits] == [identity_key(name) for name in expected]


@pytest.mark.parametrize(
    ("first", "second", "counted"),
    [
        pytest.param("local_nfo", None, False, id="只有旧 NFO"),
        pytest.param("local_nfo:jp", None, False, id="带语言后缀的旧 NFO"),
        pytest.param("local_nfo", "javdb", False, id="旧 NFO 不凑数"),
        pytest.param("javdb", None, False, id="只有一个来源组"),
        pytest.param("javdb", "javdb", False, id="同一站两部片"),
        pytest.param("r18dev:jp", "r18dev:zh_cn", False, id="同一站两种语言"),
        pytest.param("javdb", "javbus", True, id="两个来源组"),
    ],
)
async def test_cast_hits_need_two_independent_online_sources(
    repo: Repository, first: str, second: str | None, counted: bool
) -> None:
    """(fork) 影片侧佐证不算旧 NFO; 同一个名字要两个以上独立来源组写过, 跨她的影片合计."""
    await repo.upsert_metadata("AAA-001", actors=["甲野花子"], raw={first: _cast("乙野桃子")})
    if second is not None:
        await repo.upsert_metadata("AAA-002", actors=["甲野花子"], raw={second: _cast("乙野桃子")})
    refs = await repo.get_actor_film_refs((await _ids(repo))["甲野花子"])
    expected = ((identity_key("乙野桃子"), ("AAA-001", "AAA-002")),) if counted else ()
    assert refs.cast_hits == expected
