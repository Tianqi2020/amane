"""R18ReadingSource: 假会话, 不连真实库."""

from contextlib import asynccontextmanager
from typing import Any

import pytest

from amane.crawlers.r18dev.readings import R18ReadingSource
from amane.net.errors import SourceError
from amane.utils.name_variants import Reading

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Result:
    def __init__(self, rows: list[tuple[str, str | None, str | None]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str | None, str | None]]:
        return self._rows


class _Session:
    def __init__(self, tables: dict[str, list[tuple[str, str | None, str | None]]], log: list[tuple[str, Any]]) -> None:
        self._tables = tables
        self._log = log

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _Result:
        sql = str(stmt)
        table = "derived_director" if "derived_director" in sql else "derived_actress"
        self._log.append((sql, params))
        wanted = set(params["names"])
        return _Result([row for row in self._tables.get(table, []) if row[0] in wanted])


class _Db:
    def __init__(self, tables: dict[str, list[tuple[str, str | None, str | None]]], *, fail: bool = False) -> None:
        self.tables = tables
        self.log: list[tuple[str, Any]] = []
        self.fail = fail

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        if self.fail:
            raise RuntimeError("down")
        yield _Session(self.tables, self.log)


async def test_queries_with_any_and_collects_several_readings_per_name() -> None:
    db = _Db(
        {
            "derived_actress": [("真奈", "まな", "Mana"), ("真奈", "あい", None), ("愛", "あい", "Ai")],
            "derived_director": [("真奈", "まな", "Mana"), ("無読み", None, None)],
        }
    )

    found = await R18ReadingSource(db).readings(["真奈", "愛", "無読み", ""])  # type: ignore[arg-type]

    assert found["真奈"] == [Reading("真奈", "r18dev", "まな", "Mana"), Reading("真奈", "r18dev", "あい", None)]
    assert found["愛"] == [Reading("愛", "r18dev", "あい", "Ai")]
    assert "無読み" not in found
    assert all("ANY(:names)" in sql and "ORDER BY id" in sql for sql, _ in db.log)
    assert db.log[0][1]["names"] == ["愛", "無読み", "真奈"]


@pytest.mark.parametrize(
    ("kind", "first"), [("director", "derived_director"), ("actor", "derived_actress"), (None, "derived_actress")]
)
async def test_table_order_follows_the_kind(kind: str | None, first: str) -> None:
    db = _Db({"derived_actress": [("愛", "あい", None)], "derived_director": [("愛", "あい", None)]})

    await R18ReadingSource(db).readings(["愛"], kind=kind)  # type: ignore[arg-type]

    assert first in db.log[0][0]
    assert len(db.log) == 2


async def test_unavailable_database_or_failure_returns_empty() -> None:
    assert await R18ReadingSource(None).readings(["愛"]) == {}
    with pytest.raises(SourceError):  # (fork) 查询失败和「库里没有读音」分开
        await R18ReadingSource(_Db({}, fail=True)).readings(["愛"])  # type: ignore[arg-type]
    assert await R18ReadingSource(_Db({})).readings([]) == {}  # type: ignore[arg-type]


async def test_getter_is_called_on_every_query_so_a_swapped_database_is_used() -> None:
    """传 getter 时每次查询才取当前库 (r18 设置热更新换了引擎后不拿旧对象)."""
    old = _Db({"derived_actress": [("愛", "あい", "Ai")]})
    new = _Db({"derived_actress": [("愛", "めぐみ", "Megumi")]})
    current: list[_Db | None] = [old]
    source = R18ReadingSource(lambda: current[0])  # type: ignore[arg-type,return-value]

    assert (await source.readings(["愛"]))["愛"][0].romaji == "Ai"
    current[0] = new
    assert (await source.readings(["愛"]))["愛"][0].romaji == "Megumi"
    current[0] = None
    assert await source.readings(["愛"]) == {}
    assert len(old.log) == 2 and len(new.log) == 2
