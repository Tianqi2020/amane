"""(fork, Q494) 写片时查合并记忆、查同编号演员都走索引, 不逐条展开合并记录、不整表扫演员."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, text

from amane.db.models import Actor
from amane.db.repos import costars
from amane.db.repos.actor_merge_memory import merged_actor_names

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _plans(session: Any, run: Any) -> list[str]:
    """``run`` 期间发出的每条查询的执行计划."""
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def note(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        sent.append((statement, parameters))

    event.listen(connection.sync_connection, "before_cursor_execute", note)
    try:
        await run()
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", note)
    plans = []
    for statement, parameters in sent:
        found = await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
        plans.append(" | ".join(str(row[-1]) for row in found))
    return plans


async def _execute(repo: Repository, sql: str) -> None:
    async with repo._write_session() as session:
        await (await session.connection()).execute(text(sql))
        await session.commit()


_REVIEW = (
    "INSERT INTO facet_dedup_reviews (kind, names, reason, source, status, confidence, affected, created_at, decided_at, counts) "
    "VALUES ('ACTOR', '[]', '', 'LLM', 'MERGED', 1, "
    '\'{"canonical": "甲", "sources": ["乙"], "changes": [{"metadata_id": 7, "before": ["乙"], "after": ["甲"]}]}\', '
    "'2027-01-01', '2027-01-01', '{}')"
)


async def test_q494_merge_memory_does_not_expand_every_review(repo: Repository) -> None:
    await _execute(repo, _REVIEW)
    async with repo._session() as session:
        got: list[dict[str, str]] = []

        async def run() -> None:
            got.append(await merged_actor_names(session, 7))

        plans = await _plans(session, run)
    assert got == [{"乙": "甲"}]
    assert "VIRTUAL TABLE" not in plans[0], plans[0]


async def test_q494_merge_memory_follows_review_updates_and_deletes(repo: Repository) -> None:
    await _execute(repo, _REVIEW)
    await _execute(repo, "UPDATE facet_dedup_reviews SET affected = replace(affected, ': 7,', ': 8,')")
    async with repo._session() as session:
        assert await merged_actor_names(session, 7) == {}
        assert await merged_actor_names(session, 8) == {"乙": "甲"}
    await _execute(repo, "DELETE FROM facet_dedup_reviews")
    async with repo._session() as session:
        assert await merged_actor_names(session, 8) == {}


async def test_q494_same_site_id_lookup_does_not_scan_actors(repo: Repository) -> None:
    for name, number in (("甲", "11"), ("乙", "11"), ("丙", "12")):
        await repo.upsert_metadata(f"KIN-{name}", actors=[name])
        [actor] = await repo.get_actors_by_names([name])
        async with repo._write_session() as session:
            row = await session.get(Actor, actor.id)
            assert row is not None
            row.provider_ids = {"fanza": number}
            session.add(row)
            await session.commit()
    actors = {a.name: a for a in await repo.get_actors_by_names(["甲", "乙", "丙"])}
    async with repo._session() as session:
        found = await costars._provider_kin(session, [actors["甲"]])
        assert found == {("fanza", "11"): {actors["甲"].id, actors["乙"].id}}

        async def run() -> None:
            await costars._provider_kin(session, [actors["甲"]])

        plans = await _plans(session, run)
    assert not [p for p in plans if "SCAN actors" in p], plans


async def test_q494_same_site_id_lookup_sees_the_current_transaction(repo: Repository) -> None:
    for name in ("甲", "乙"):
        await repo.upsert_metadata(f"TX-{name}", actors=[name])
    actors = {a.name: a for a in await repo.get_actors_by_names(["甲", "乙"])}
    async with repo._write_session() as session:
        first = await session.get(Actor, actors["甲"].id)
        assert first is not None
        first.provider_ids = {"fanza": "21"}
        session.add(first)
        await session.commit()
    async with repo._write_session() as session:
        assert await costars._provider_kin(session, [actors["甲"]]) == {}
        second = await session.get(Actor, actors["乙"].id)
        assert second is not None
        second.provider_ids = {"fanza": "21"}
        session.add(second)
        actors["甲"].provider_ids = {"fanza": "21"}
        found = await costars._provider_kin(session, [actors["甲"]])
    assert found == {("fanza", "21"): {actors["甲"].id, actors["乙"].id}}


async def test_q494_many_spellings_still_filter_films_inside_the_database(repo: Repository) -> None:
    for index in range(5):
        await repo.upsert_metadata(f"SP-{index:03d}", raw={"r18dev:jp": {"actors": [{"name": f"人{index}"}]}})
    many = [*(f"查无{i}" for i in range(200)), "人3"]

    assert [number async for number, _ in repo._films_mentioning(many)] == ["SP-003"]
