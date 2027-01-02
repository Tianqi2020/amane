"""(fork) 按表定义读写原样的行 (不经类型转换), 以及「谁引用了这张表」."""

from collections.abc import Iterable, Mapping
from functools import cache
from typing import Any

from sqlalchemy import Table, UniqueConstraint, text
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.removal_log import record_row

_IN_CHUNK = 500

SOFT_REFERENCES: Mapping[str, str] = {
    "metadata_id": "metadata",
    "actor_id": "actors",
    "media_file_id": "media_files",
    "group_id": "task_groups",
    "library_id": "libraries",
    "organize_target_id": "libraries",
    "misfit_target_id": "libraries",
}
"""没声明外键但按列名指向别的表的列."""


_DETACHED = frozenset({"organize_intents"})
"""(fork, Q626) 按编号指向文件行但不随它删: 不算子表. 旧留档里记下的删除照样能放回 (编号经 ``references`` 换)."""


def table_of(name: str) -> Table:
    return SQLModel.metadata.tables[name]


def pk_of(name: str) -> tuple[str, ...]:
    if name not in SQLModel.metadata.tables:  # 旧留档里的表现在没有了: 放回时另行说明
        return ("id",)
    return tuple(c.name for c in table_of(name).primary_key.columns)


def has_rowid_id(name: str) -> bool:
    """主键是单个自增 ``id``: 放回时可以换号."""
    return pk_of(name) == ("id",)


@cache
def references(name: str) -> tuple[tuple[str, str], ...]:
    """这张表每个指向别表的列: ``(列, 目标表)``. 外键来自表定义, 另加按列名的软引用."""
    if name not in SQLModel.metadata.tables:
        return ()
    table = table_of(name)
    out = {fk.parent.name: fk.column.table.name for fk in table.foreign_keys}
    for column in table.columns:
        target = SOFT_REFERENCES.get(column.name)
        if (
            target
            and column.name not in out
            and (target != name or column.name != "library_id")
            and target in SQLModel.metadata.tables
        ):
            out[column.name] = target
    return tuple(sorted(out.items()))


def referencing(name: str) -> list[tuple[str, str]]:
    """引用 ``name`` 表的 ``(子表, 列)``: 删它时可能被连带删掉或解绑的行. 从表定义枚举, 不手写清单."""
    return sorted(
        (table, column)
        for table in SQLModel.metadata.tables
        if table not in _DETACHED
        for column, target in references(table)
        if target == name
    )


def unique_keys(name: str) -> list[tuple[str, ...]]:
    table = table_of(name)
    keys = [tuple(c.name for c in u.columns) for u in table.constraints if isinstance(u, UniqueConstraint)]
    keys += [  # 部分唯一索引 (只约束现行行) 认不出历史行, 不算
        tuple(c.name for c in i.columns)
        for i in table.indexes
        if i.unique
        and i.dialect_options["sqlite"].get("where") is None
        and len(i.expressions) == len(i.columns)  # 含表达式的索引 (番号不分大小写) 只剩部分列, 认不出行
    ]
    return sorted(k for k in keys if k)


SLIM_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "metadata": (
        "id",
        "number",
        "variant",
        "created_at",
        "updated_at",
        "actors",
        "directors",
        "tags",
        "studio",
        "publisher",
        "series",
        "field_sources",
        "locked_fields",
        "user_locked_fields",
    )
}
"""批量改名 / 删分类只改这几列: 取前后像、放回时只取它们, 不带整行抓取原文."""


async def select_rows(
    session: AsyncSession, table: str, column: str, values: Iterable[Any], columns: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    conn = await session.connection()
    wanted = [v for v in dict.fromkeys(values) if v is not None]
    out: list[dict[str, Any]] = []
    picked = "*" if columns is None else ", ".join(f'"{c}"' for c in columns)
    for start in range(0, len(wanted), _IN_CHUNK):
        chunk = wanted[start : start + _IN_CHUNK]
        marks = ", ".join(f":v{i}" for i in range(len(chunk)))
        sql = f'SELECT {picked} FROM "{table_of(table).name}" WHERE "{column}" IN ({marks})'
        result = await conn.execute(text(sql), {f"v{i}": v for i, v in enumerate(chunk)})
        out += [dict(row) for row in result.mappings().all()]
    return out


async def find_rows(
    session: AsyncSession, table: str, keys: Iterable[tuple[Any, ...]], columns: Iterable[str] | None = None
) -> dict[tuple[Any, ...], dict[str, Any]]:
    """按主键一次取一批 (先按第一列查, 再按整个主键挑)."""
    wanted = set(keys)
    if not wanted:
        return {}
    pk = pk_of(table)
    found = await select_rows(session, table, pk[0], [key[0] for key in wanted], columns)
    out = {tuple(row[c] for c in pk): row for row in found}
    return {key: row for key, row in out.items() if key in wanted}


async def find_row(session: AsyncSession, table: str, key: Mapping[str, Any]) -> dict[str, Any] | None:
    conn = await session.connection()
    where = " AND ".join(f'"{c}" IS :k{i}' for i, c in enumerate(key))
    result = await conn.execute(
        text(f'SELECT * FROM "{table_of(table).name}" WHERE {where} LIMIT 1'),
        {f"k{i}": v for i, v in enumerate(key.values())},
    )
    row = result.mappings().first()
    return dict(row) if row is not None else None


def _written(session: AsyncSession, table: str, *ids: Any) -> None:
    """(fork) 这里的写入不经 ORM: 改到演员时登记, 提交后内存索引才会重读."""
    if table == "actors":
        # 放在这里: 演员索引经 aggregate → media 走到仓库层, 顶层导入会和本包成环
        from ..db.actor_page_index import note_actor_rows

        note_actor_rows(session, [i for i in ids if i is not None])


async def insert_row(session: AsyncSession, table: str, row: Mapping[str, Any]) -> int | None:
    """原样写回 (现在的表里没有的列丢掉). 返回 rowid; 撞唯一键没写进去返回 None."""
    conn = await session.connection()
    present = {r[1] for r in (await conn.execute(text(f'PRAGMA table_info("{table_of(table).name}")'))).all()}
    columns = [c for c in row if c in present]
    names = ", ".join(f'"{c}"' for c in columns)
    marks = ", ".join(f":p{i}" for i in range(len(columns)))
    result = await conn.execute(
        text(f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({marks})'),
        {f"p{i}": row[c] for i, c in enumerate(columns)},
    )
    if not result.rowcount:
        return None
    rowid = result.lastrowid or 0
    _written(session, table, rowid)
    return rowid


async def update_row(session: AsyncSession, table: str, key: Mapping[str, Any], values: Mapping[str, Any]) -> None:
    conn = await session.connection()
    sets = ", ".join(f'"{c}" = :p{i}' for i, c in enumerate(values))
    where = " AND ".join(f'"{c}" IS :k{i}' for i, c in enumerate(key))
    params = {f"p{i}": v for i, v in enumerate(values.values())} | {f"k{i}": v for i, v in enumerate(key.values())}
    await conn.execute(text(f'UPDATE "{table_of(table).name}" SET {sets} WHERE {where}'), params)
    _written(session, table, key.get("id"))


async def delete_rows(session: AsyncSession, table: str, rows: list[dict[str, Any]]) -> None:
    """按 ``id`` 一次删一批; ``rows`` 是这些行删前的样子."""
    for row in rows:  # (fork) 撤销删掉的行备份里不算无故不见
        record_row(table, row)
    conn = await session.connection()
    marks = ", ".join(f":v{i}" for i in range(len(rows)))
    await conn.execute(
        text(f'DELETE FROM "{table_of(table).name}" WHERE id IN ({marks})'),
        {f"v{i}": row["id"] for i, row in enumerate(rows)},
    )
    _written(session, table, *(row["id"] for row in rows))


async def delete_row(session: AsyncSession, table: str, key: Mapping[str, Any]) -> None:
    if (row := await find_row(session, table, key)) is not None:  # (fork) 撤销删掉的行备份里不算无故不见
        record_row(table, row)
    conn = await session.connection()
    where = " AND ".join(f'"{c}" IS :k{i}' for i, c in enumerate(key))
    await conn.execute(
        text(f'DELETE FROM "{table_of(table).name}" WHERE {where}'), {f"k{i}": v for i, v in enumerate(key.values())}
    )
    _written(session, table, key.get("id"))
