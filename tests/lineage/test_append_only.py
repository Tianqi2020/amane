"""第二层通用只追加底座: 公共列、追加取代旧行、读当前有效行与全部历史."""

from collections.abc import AsyncGenerator
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

from amane.lineage import append_only as ao

TABLE = "demo_records"


@pytest_asyncio.fixture
async def conn(tmp_path: Path) -> AsyncGenerator[aiosqlite.Connection]:
    async with aiosqlite.connect(tmp_path / "t.db") as c:
        await ao.ensure_table(c, TABLE, "number TEXT NOT NULL, field TEXT NOT NULL, value TEXT")
        yield c


@pytest.mark.asyncio
async def test_append_fills_common_columns(conn: aiosqlite.Connection) -> None:
    row_id = await ao.append_row(conn, TABLE, {"number": "A-1", "field": "title", "value": "x"}, source="scrape")
    [row] = await ao.current_rows(conn, TABLE)
    assert row["id"] == row_id and row["source"] == "scrape" and row["superseded_at"] is None
    assert row["created_at"] and row["code_version"]


@pytest.mark.asyncio
async def test_same_key_supersedes_and_points_to_the_new_row(conn: aiosqlite.Connection) -> None:
    key = {"number": "A-1", "field": "title"}
    first = await ao.append_row(conn, TABLE, {**key, "value": "x"}, key=key)
    second = await ao.append_row(conn, TABLE, {**key, "value": "y"}, key=key)
    other = await ao.append_row(
        conn, TABLE, {"number": "B-2", "field": "title", "value": "z"}, key={"number": "B-2", "field": "title"}
    )
    assert {r["id"] for r in await ao.current_rows(conn, TABLE)} == {second, other}
    history = await ao.history_rows(conn, TABLE, {"number": "A-1"})
    assert [r["id"] for r in history] == [first, second]
    assert history[0]["superseded_by"] == second and history[0]["superseded_at"] and history[1]["superseded_by"] is None


@pytest.mark.asyncio
async def test_batch_is_superseded_by_the_first_new_row_of_the_same_key(conn: aiosqlite.Connection) -> None:
    old = await ao.append_rows(
        conn, TABLE, [{"number": "A-1", "field": "tags", "value": v} for v in "ab"], key_columns=("number", "field")
    )
    new = await ao.append_rows(
        conn, TABLE, [{"number": "A-1", "field": "tags", "value": v} for v in "cd"], key_columns=("number", "field")
    )
    assert {r["id"] for r in await ao.current_rows(conn, TABLE)} == set(new)
    assert {r["superseded_by"] for r in await ao.history_rows(conn, TABLE) if r["id"] in old} == {new[0]}


@pytest.mark.asyncio
async def test_common_and_unsafe_columns_are_refused(conn: aiosqlite.Connection) -> None:
    with pytest.raises(ValueError, match="公共列"):
        await ao.append_row(conn, TABLE, {"number": "A", "field": "f", "created_at": "x"})
    with pytest.raises(ValueError, match="非法"):
        await ao.append_row(conn, TABLE, {"number; DROP TABLE x": "A"})
