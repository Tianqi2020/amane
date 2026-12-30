"""第二层 (项目处理结果) 的通用只追加底座: 公共列约定、追加并取代旧行、读取当前有效行.

所有第二层的表 (``identity_judgments`` / ``identity_site_verdicts`` / ``field_values`` / ``field_disagreements``,
以及和谐词线程的 ``unmask_decisions``) 都按同一格式建, 追溯查询一个入口就能查到全部:

========================  ====================================================================
列                        含义
========================  ====================================================================
``id``                    自增主键
``created_at``            写入时间, UTC ISO (秒)
``superseded_at``         被取代的时间; NULL 表示当前有效
``superseded_by``         取代它的新行的 ``id`` (填新行 id, 不是时间); NULL 表示当前有效; 0 表示「被取代为空」(这一项后来没有值了, 没有新行可指)
``code_version``          写入时的代码版本, 统一取 ``build_info.code_version()``
``source``                产生这行的路径: ``scrape`` / ``narrow`` / ``review:online`` / ``manual`` ...
``decided_by``            谁定的: ``system`` / ``user`` / ``llm`` / 具体线程; 可空
``note``                  理由 / 备注; 可空
========================  ====================================================================

用法 (表自己的业务列写在 ``columns_sql`` 里, 公共列由底座补)::

    await ensure_table(conn, "unmask_decisions", "metadata_id INTEGER NOT NULL, field TEXT NOT NULL, ...",
                       indexes=("CREATE INDEX IF NOT EXISTS ix_x ON unmask_decisions(metadata_id)",))
    new_id = await append_row(conn, "unmask_decisions", {"metadata_id": 1, "field": "title", ...},
                              key={"metadata_id": 1, "field": "title", "start": 3},  # 同一逻辑键的旧行被取代
                              source="review", decided_by="user", note="人工确认")
    rows = await current_rows(conn, "unmask_decisions", {"metadata_id": 1})     # 只含未被取代的
    log = await history_rows(conn, "unmask_decisions", {"metadata_id": 1})      # 含已被取代的, 按 id 升序

只追加: 不更新业务列、不删行; 改判时新增一行, 旧行的 ``superseded_at`` / ``superseded_by`` 指向新行.
``key`` 为 None 时不取代任何行 (纯日志式的表, 例如逐站判定行跟着它的判定行走).
表名与列名只能是字母数字下划线 (拼进 SQL 前会校验); 值一律走参数绑定.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from ..build_info import code_version as _code_version

COMMON_COLUMNS: tuple[str, ...] = (
    "created_at",
    "superseded_at",
    "superseded_by",
    "code_version",
    "source",
    "decided_by",
    "note",
)

_COMMON_DDL = (
    "created_at TEXT NOT NULL, superseded_at TEXT, superseded_by INTEGER, code_version TEXT NOT NULL, "
    "source TEXT NOT NULL DEFAULT '', decided_by TEXT, note TEXT"
)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"非法的表名或列名: {name!r}")
    return name


def is_identifier(name: str) -> bool:
    """能放进 SQL 当表名 / 列名的名字 (字母数字下划线)."""
    return _IDENT.match(name) is not None


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def table_sql(table: str, columns_sql: str) -> str:
    """建表语句: ``id`` + 业务列 + 公共列."""
    return f"CREATE TABLE IF NOT EXISTS {_ident(table)} (id INTEGER PRIMARY KEY AUTOINCREMENT, {columns_sql}, {_COMMON_DDL})"


async def ensure_table(
    conn: aiosqlite.Connection, table: str, columns_sql: str, *, indexes: Sequence[str] = ()
) -> None:
    await conn.execute(table_sql(table, columns_sql))
    await conn.execute(
        f"CREATE INDEX IF NOT EXISTS ix_{table}_current ON {table}(superseded_by) WHERE superseded_by IS NULL"
    )
    for statement in indexes:
        await conn.execute(statement)
    await conn.commit()


def _where(where: Mapping[str, Any] | None) -> tuple[str, list[Any]]:
    if not where:
        return "", []
    parts: list[str] = []
    params: list[Any] = []
    for column, value in where.items():
        if value is None:
            parts.append(f"{_ident(column)} IS NULL")
        else:
            parts.append(f"{_ident(column)} = ?")
            params.append(value)
    return " AND ".join(parts), params


def _text(value: Any) -> Any:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        if isinstance(value, (list, tuple, dict))
        else value
    )


async def append_row(
    conn: aiosqlite.Connection,
    table: str,
    values: Mapping[str, Any],
    *,
    key: Mapping[str, Any] | None = None,
    source: str = "",
    decided_by: str | None = None,
    note: str | None = None,
    code_version: str | None = None,
    commit: bool = True,
) -> int:
    """追加一行; ``key`` 给出时, 同键里原先没被取代的各行标为被它取代 (``superseded_at`` = 现在, ``superseded_by`` = 新行 id)."""
    for column in values:
        _ident(column)
        if column in COMMON_COLUMNS or column == "id":
            raise ValueError(f"公共列由底座填写, 不能在 values 里给: {column}")
    stamp = now_iso()
    row = {
        # 列表 / 字典值 (``steps`` / ``derived_from`` 等 JSON 文本列) 统一序列化: 任何入口传了 list, sqlite 也不会绑定失败
        **{c: _text(v) for c, v in values.items()},
        "created_at": stamp,
        "code_version": code_version or _code_version(),
        "source": source,
        "decided_by": decided_by,
        "note": note,
    }
    columns = list(row)
    cur = await conn.execute(
        f"INSERT INTO {_ident(table)} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        [row[c] for c in columns],
    )
    new_id = cur.lastrowid
    assert new_id is not None
    if key is not None:
        clause, params = _where(key)
        extra = f" AND {clause}" if clause else ""
        await conn.execute(
            f"UPDATE {table} SET superseded_at = ?, superseded_by = ? WHERE id <> ? AND superseded_by IS NULL{extra}",
            [stamp, new_id, new_id, *params],
        )
    if commit:
        await conn.commit()
    return int(new_id)


async def _select(
    conn: aiosqlite.Connection,
    table: str,
    where: Mapping[str, Any] | None,
    *,
    current: bool,
    order_by: str,
    limit: int | None,
) -> list[dict[str, Any]]:
    clause, params = _where(where)
    conditions = [c for c in (clause, "superseded_by IS NULL" if current else "") if c]
    sql = f"SELECT * FROM {_ident(table)}"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    # 按 id 出序时写成 ``+id`` (值和顺序不变): 库里没有统计信息, 写 ``id`` 时 SQLite 为省一次排序会改走
    # ``ix_<表>_current(superseded_by)``, 等于扫全部现行行再过滤番号; ``+`` 让它改用番号等条件列的索引.
    # 没有 ``where`` 时保持原样: 没有别的索引可选, 加了只会让整表读取多排一次序.
    plus = "+" if order_by == "id" and clause else ""
    sql += f" ORDER BY {plus}{_ident(order_by)}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    conn.row_factory = aiosqlite.Row
    async with conn.execute(sql, params) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def current_rows(
    conn: aiosqlite.Connection,
    table: str,
    where: Mapping[str, Any] | None = None,
    *,
    order_by: str = "id",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """当前有效的行 (没被取代的); ``where`` 里的值为 None 时按 IS NULL 比."""
    return await _select(conn, table, where, current=True, order_by=order_by, limit=limit)


async def history_rows(
    conn: aiosqlite.Connection, table: str, where: Mapping[str, Any] | None = None, *, order_by: str = "id"
) -> list[dict[str, Any]]:
    """含已被取代的全部行, 按 ``order_by`` 升序."""
    return await _select(conn, table, where, current=False, order_by=order_by, limit=None)


async def append_rows(
    conn: aiosqlite.Connection,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    key_columns: Sequence[str],
    source: str = "",
    decided_by: str | None = None,
    note: str | None = None,
    code_version: str | None = None,
    commit: bool = True,
) -> list[int]:
    """一批行一起追加 (例如一个列表字段的逐项行); 同键 (``key_columns`` 取值相同) 的旧行整体被这批里**同键的第一行**取代.

    ``key_columns`` 的值取自各行自己; 一批里有多个键时, 各键的旧行各自被该键第一行取代. 空批什么也不做.
    """
    ids: list[int] = []
    first_for_key: dict[tuple[Any, ...], int] = {}
    for values in rows:
        row_id = await append_row(
            conn,
            table,
            values,
            source=source,
            decided_by=decided_by,
            note=note,
            code_version=code_version,
            commit=False,
        )
        ids.append(row_id)
        first_for_key.setdefault(tuple(values.get(c) for c in key_columns), row_id)
    stamp = now_iso()
    for key_values, new_id in first_for_key.items():
        clause, params = _where(dict(zip(key_columns, key_values, strict=True)))
        await conn.execute(
            f"UPDATE {_ident(table)} SET superseded_at = ?, superseded_by = ? "
            f"WHERE +id < ? AND superseded_by IS NULL AND {clause}",  # ``+id``: 同 ``_select``, 写 ``id <`` 会走 current 索引
            [stamp, new_id, new_id, *params],
        )
    if commit:
        await conn.commit()
    return ids
