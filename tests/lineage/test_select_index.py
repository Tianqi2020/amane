"""``append_only._select`` 按番号读现行行要走番号索引, 不走 ``ix_<表>_current`` (后者等于扫全部现行行); 取回的行与写 ``ORDER BY id`` 时相同."""

from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
import pytest_asyncio

from amane.lineage import append_only as ao
from amane.lineage.store import DISAGREEMENTS, JUDGMENTS, TRANSLATIONS, VALUES, VERDICTS, LineageStore

NUMBERS = ("AAA-001", "BBB-002", "CCC-003")


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    conn = await s.connection()
    # 多番号、两个分版、三轮 (后一轮取代前一轮), 番号交错写入
    for round_ in range(3):
        for number in NUMBERS:
            for variant in ("", "U"):
                base = {"number": number, "variant": variant}
                judgment = await ao.append_row(conn, JUDGMENTS, _filled(await _required(s, JUDGMENTS), base), key=base)
                for table in (VERDICTS, VALUES, TRANSLATIONS, DISAGREEMENTS):
                    extra = {**base, "judgment_id": judgment, "field": f"f{round_}", "site_key": f"s{round_}"}
                    row = _filled(await _required(s, table), extra, await _columns(s, table))
                    await ao.append_rows(conn, table, [row, row], key_columns=("number", "variant"))
    yield s
    await s.close()


async def _columns(store: LineageStore, table: str) -> dict[str, tuple[str, bool]]:
    conn = await store.connection()
    async with conn.execute(f"PRAGMA table_info({table})") as cur:
        return {str(r[1]): (str(r[2]).upper(), bool(r[3]) and r[4] is None) for r in await cur.fetchall()}


async def _required(store: LineageStore, table: str) -> dict[str, str]:
    skip = {"id", *ao.COMMON_COLUMNS}
    return {
        name: kind for name, (kind, required) in (await _columns(store, table)).items() if required and name not in skip
    }


def _filled(
    required: Mapping[str, str], values: Mapping[str, Any], columns: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    row: dict[str, Any] = {name: 0 if kind == "INTEGER" else "x" for name, kind in required.items()}
    row.update({k: v for k, v in values.items() if columns is None or k in columns})
    return row


async def _traced(store: LineageStore, table: str, where: Mapping[str, Any], current: bool) -> tuple[str, list[dict]]:
    """实际执行的 SQL (带参数值) 和取回的行."""
    conn = await store.connection()
    seen: list[str] = []
    await conn.set_trace_callback(seen.append)
    rows = await (ao.current_rows if current else ao.history_rows)(conn, table, where)
    await conn.set_trace_callback(lambda _sql: None)
    [sql] = [s for s in seen if s.startswith("SELECT * FROM")]
    return sql, rows


async def _plan(store: LineageStore, sql: str) -> str:
    conn = await store.connection()
    async with conn.execute(f"EXPLAIN QUERY PLAN {sql}") as cur:
        return " / ".join(str(r[3]) for r in await cur.fetchall())


@pytest.mark.parametrize("table", [JUDGMENTS, VERDICTS, VALUES, TRANSLATIONS])
@pytest.mark.asyncio
async def test_current_rows_by_number_use_the_number_index(store: LineageStore, table: str) -> None:
    sql, rows = await _traced(store, table, {"number": "BBB-002", "variant": ""}, current=True)
    plan = await _plan(store, sql)
    assert f"ix_{table}_number" in plan and f"ix_{table}_current" not in plan, plan
    assert rows


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("table", [JUDGMENTS, VERDICTS, VALUES, TRANSLATIONS, DISAGREEMENTS])
@pytest.mark.asyncio
async def test_rows_and_order_are_the_same_as_plain_order_by_id(store: LineageStore, table: str, current: bool) -> None:
    conn = await store.connection()
    conn.row_factory = aiosqlite.Row
    wheres: list[dict[str, Any]] = [{"number": n, "variant": v} for n in NUMBERS for v in ("", "U")]
    for where in [*wheres, {"number": "AAA-001"}, {}]:
        clause = " AND ".join([*(f"{k} = ?" for k in where), *(["superseded_by IS NULL"] if current else [])])
        sql = f"SELECT * FROM {table}{' WHERE ' + clause if clause else ''} ORDER BY id"
        async with conn.execute(sql, list(where.values())) as cur:
            expected = [dict(r) for r in await cur.fetchall()]
        assert expected, where
        got = await (ao.current_rows if current else ao.history_rows)(conn, table, where)
        assert got == expected, where
