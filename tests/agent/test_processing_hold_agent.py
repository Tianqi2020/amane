"""(fork) 智能助手: 暂停处理的片不进查询结果, 按番号问到只回答「暂停处理」."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.agent.cache import ResultCache
from amane.agent.executor import QueryExecutor
from amane.agent.sql import ReadonlySqlSandbox, SqlSandboxError
from amane.db.holds import HoldReason
from amane.db.repos import HoldEntry

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


@pytest_asyncio.fixture
async def env(repo: Repository, tmp_path: Path) -> QueryExecutor:
    await repo.upsert_metadata(number="ZZT-901", title="secret heroine story", actors=["甲"])
    await repo.upsert_metadata(number="ZZT-902", title="public title", actors=["乙"])
    await repo.add_processing_holds([HoldEntry("ZZT-901", HoldReason.OTHER)], initialize=True)
    return QueryExecutor(ReadonlySqlSandbox(tmp_path / "amane.db"), ResultCache(ttl_s=60, max_entries=8))


async def _rows(executor: QueryExecutor, repo: Repository, sql: str) -> list[list]:
    result = await executor.run_sql(sql, timeout_ms=5000, hidden=await repo.hidden_films())
    return result.rows


@pytest.mark.asyncio
async def test_held_films_are_not_in_results_or_counts(env: QueryExecutor, repo: Repository) -> None:
    assert await _rows(env, repo, "SELECT number FROM metadata") == [["ZZT-902"]]
    assert await _rows(env, repo, "SELECT count(*) FROM metadata") == [[1]]
    for sql in (
        "SELECT m.title, a.name FROM metadata m JOIN metadata_actors l ON l.metadata_id = m.id "
        "JOIN actors a ON a.id = l.actor_id",
        "WITH x AS (SELECT * FROM metadata) SELECT title, '甲' FROM x",
    ):
        rows = await _rows(env, repo, sql)
        assert [row[0] for row in rows] == ["public title"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    ["SELECT title FROM main.metadata", 'SELECT title FROM "main".metadata', "SELECT title FROM main /*x*/ . metadata"],
)
async def test_the_main_schema_cannot_be_named(env: QueryExecutor, repo: Repository, sql: str) -> None:
    with pytest.raises(SqlSandboxError):
        await _rows(env, repo, sql)


@pytest.mark.asyncio
async def test_asking_by_number_or_title_is_recognized(env: QueryExecutor, repo: Repository) -> None:
    hidden = await repo.hidden_films()
    assert hidden is not None and hidden.count == 1
    assert hidden.asks_about("SELECT * FROM metadata WHERE number = 'zzt901'")
    assert hidden.asks_about("SELECT * FROM metadata WHERE title LIKE '%secret heroine story%'")
    assert hidden.asks_about("ZZT-901 是什么")
    assert not hidden.asks_about("SELECT * FROM metadata WHERE number = 'ZZT-902'")


@pytest.mark.asyncio
async def test_without_holds_nothing_changes(repo: Repository) -> None:
    assert await repo.hidden_films() is None
