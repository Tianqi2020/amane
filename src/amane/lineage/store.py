"""第二层的存储: 独立 SQLite (``lineage.db``), 不经 Alembic, 只追加, 不覆盖、不删除; 数据管理页归「受保护」.

表 (公共列见 ``append_only``):

- ``identity_judgments``: 每部片每次判定一行 (一次刮削 / 窄化重聚合 / 用户点选 / 放行的结论).
- ``identity_site_verdicts``: 每次判定、每个站一行; 用户的「是旧 NFO / 网上那部」选择也记在这里 (``verdict`` 为 ``released`` 等).
- ``field_values``: 每次写库、每部片、每个字段、每个值一行 (列表字段逐项一行).
- ``field_disagreements``: 字段分歧清单 (按独立站点组计票).

写入顺序: 第一层 -> 第二层 -> 主库指针 (``metadata.lineage_judgment_id``). 第二层写失败只记 error, 不挡刮削, 指针不更新,
自检会把这部片列为「库值无来源记录」.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import aiosqlite
import structlog

from . import append_only as ao

logger = structlog.get_logger()

JUDGMENTS = "identity_judgments"
VERDICTS = "identity_site_verdicts"
VALUES = "field_values"
DISAGREEMENTS = "field_disagreements"

_JUDGMENT_COLUMNS = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', task_id INTEGER, "
    "media_file_id INTEGER, file_duration_s REAL, tol_percent REAL, tol_minutes REAL, "
    "witness_decision TEXT, witness_strength TEXT, witness_note TEXT, main_sites TEXT, settled INTEGER, "
    "review_id INTEGER, settings_fingerprint TEXT"
)
_VERDICT_COLUMNS = (
    "judgment_id INTEGER NOT NULL, metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', "
    "site_key TEXT NOT NULL, payload_sha256 TEXT, snapshot_task_id INTEGER, cached INTEGER, "
    "verdict TEXT NOT NULL, duration_relation TEXT, site_runtime INTEGER, relation_to_witness TEXT, "
    "conflicts_with TEXT, dimensions TEXT, basis TEXT, strength TEXT, ruling_id INTEGER, product_key TEXT"
)
_VALUE_COLUMNS = (
    "judgment_id INTEGER NOT NULL, metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', "
    "task_id INTEGER, field TEXT NOT NULL, item_index INTEGER NOT NULL DEFAULT 0, item_group TEXT, "
    "value TEXT, value_hash TEXT NOT NULL, origin TEXT NOT NULL, source_key TEXT, payload_sha256 TEXT, "
    "derived_from TEXT, steps TEXT, raw_value_hash TEXT, resource_url TEXT, locked INTEGER NOT NULL DEFAULT 0"
)
_DISAGREEMENT_COLUMNS = (
    "metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', task_id INTEGER, "
    "field TEXT NOT NULL, chosen_source TEXT, majority TEXT, values_by_site TEXT"
)


def value_hash(value: Any) -> str:
    """值的哈希 (规范 JSON 的 sha256); 自检用它比库里当前值与记录."""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def payload_sha256(snapshot: Mapping[str, Any]) -> str:
    """快照内容的哈希: 先去掉 ``_`` 开头的标记键 (``_stale`` / ``_identity`` / ``_rescue`` ...) 再算, 与第一层归档的口径一致,
    同一份快照只因多了个标记不会对不上."""
    body = {k: v for k, v in snapshot.items() if not str(k).startswith("_")}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class LineageStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def path(self) -> str:
        return self._db_path

    async def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    conn = await aiosqlite.connect(self._db_path)
                    await conn.execute("PRAGMA journal_mode=WAL")
                    await ao.ensure_table(
                        conn,
                        JUDGMENTS,
                        _JUDGMENT_COLUMNS,
                        indexes=(f"CREATE INDEX IF NOT EXISTS ix_{JUDGMENTS}_number ON {JUDGMENTS}(number, variant)",),
                    )
                    await ao.ensure_table(
                        conn,
                        VERDICTS,
                        _VERDICT_COLUMNS,
                        indexes=(
                            f"CREATE INDEX IF NOT EXISTS ix_{VERDICTS}_judgment ON {VERDICTS}(judgment_id)",
                            f"CREATE INDEX IF NOT EXISTS ix_{VERDICTS}_number ON {VERDICTS}(number, site_key)",
                        ),
                    )
                    await ao.ensure_table(
                        conn,
                        VALUES,
                        _VALUE_COLUMNS,
                        indexes=(
                            f"CREATE INDEX IF NOT EXISTS ix_{VALUES}_number ON {VALUES}(number, variant, field)",
                            f"CREATE INDEX IF NOT EXISTS ix_{VALUES}_judgment ON {VALUES}(judgment_id)",
                            f"CREATE INDEX IF NOT EXISTS ix_{VALUES}_payload ON {VALUES}(payload_sha256)",
                        ),
                    )
                    await ao.ensure_table(conn, DISAGREEMENTS, _DISAGREEMENT_COLUMNS)
                    self._conn = conn
        return self._conn

    async def record_judgment(
        self,
        judgment: Mapping[str, Any],
        verdicts: Sequence[Mapping[str, Any]],
        values: Sequence[Mapping[str, Any]],
        *,
        source: str,
        decided_by: str = "system",
        note: str | None = None,
    ) -> int:
        """一次判定连同逐站结论与字段取值一起写 (一个事务); 同一部片原先当前的判定与字段取值被取代. 返回判定 id."""
        conn = await self.connection()
        number, variant = str(judgment["number"]), str(judgment.get("variant") or "")
        async with self._lock:
            try:
                judgment_id = await ao.append_row(
                    conn,
                    JUDGMENTS,
                    {**judgment, "variant": variant},
                    key={"number": number, "variant": variant},
                    source=source,
                    decided_by=decided_by,
                    note=note,
                    commit=False,
                )
                for row in verdicts:
                    await ao.append_row(
                        conn,
                        VERDICTS,
                        {**row, "judgment_id": judgment_id, "number": number, "variant": variant},
                        source=source,
                        decided_by=decided_by,
                        commit=False,
                    )
                await ao.append_rows(
                    conn,
                    VALUES,
                    [{**row, "judgment_id": judgment_id, "number": number, "variant": variant} for row in values],
                    key_columns=("number", "variant", "field"),
                    source=source,
                    decided_by=decided_by,
                    commit=False,
                )
                # 这次没有取值的字段 (值变空了): 旧行也要标为被取代, 否则自检会把过期的值当成当前来源.
                present = {str(row["field"]) for row in values}
                stamp = ao.now_iso()
                await conn.execute(
                    f"UPDATE {VALUES} SET superseded_at = ?, superseded_by = 0 WHERE number = ? AND variant = ? "
                    f"AND superseded_by IS NULL AND judgment_id <> ? AND field NOT IN ({','.join('?' * len(present)) or 'NULL'})",
                    [stamp, number, variant, judgment_id, *sorted(present)],
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return judgment_id

    async def record_changes(
        self,
        number: str,
        variant: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        fields: Sequence[str],
        source: str,
        decided_by: str = "system",
        note: str | None = None,
    ) -> None:
        """非刮削入口 (手改、批量改名...) 的字段取值记录: 只取代这几个字段原先当前的行, 沿用当前判定 id (没有则 0).

        ``fields`` 里这次值变空的字段也要取代旧行, 所以不能只看 ``rows``.
        """
        conn = await self.connection()
        async with self._lock:
            current = await ao.current_rows(conn, JUDGMENTS, {"number": number, "variant": variant})
            judgment_id = int(current[0]["id"]) if current else 0
            for name in fields:
                batch = [
                    {**row, "judgment_id": judgment_id, "number": number, "variant": variant}
                    for row in rows
                    if row["field"] == name
                ]
                if batch:
                    await ao.append_rows(
                        conn,
                        VALUES,
                        batch,
                        key_columns=("number", "variant", "field"),
                        source=source,
                        decided_by=decided_by,
                        note=note,
                        commit=False,
                    )
                else:
                    await conn.execute(
                        f"UPDATE {VALUES} SET superseded_at = ?, superseded_by = 0 "
                        "WHERE number = ? AND variant = ? AND field = ? AND superseded_by IS NULL",
                        (ao.now_iso(), number, variant, name),
                    )
            await conn.commit()

    async def set_metadata_id(self, judgment_id: int, metadata_id: int) -> None:
        """判定写在条目存在之前时补上条目 id (判定、逐站结论、字段取值三张表)."""
        conn = await self.connection()
        async with self._lock:
            for table, column in ((JUDGMENTS, "id"), (VERDICTS, "judgment_id"), (VALUES, "judgment_id")):
                await conn.execute(
                    f"UPDATE {table} SET metadata_id = ? WHERE {column} = ? AND metadata_id IS NULL",
                    (metadata_id, judgment_id),
                )
            await conn.commit()

    async def record_disagreements(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        number: str,
        variant: str = "",
        metadata_id: int | None = None,
        task_id: int | None = None,
        source: str = "scrape",
    ) -> None:
        """字段分歧清单: 这部片原先当前的分歧整体被这次取代 (这次没有分歧时旧的也标为被取代)."""
        conn = await self.connection()
        async with self._lock:
            payload = [
                {
                    "metadata_id": metadata_id,
                    "number": number,
                    "variant": variant,
                    "task_id": task_id,
                    "field": row["field"],
                    "chosen_source": row.get("chosen_source"),
                    "majority": dumps(row.get("majority")),
                    "values_by_site": dumps(row.get("values")),
                }
                for row in rows
            ]
            if payload:
                await ao.append_rows(
                    conn, DISAGREEMENTS, payload, key_columns=("number", "variant"), source=source, commit=False
                )
            else:
                await conn.execute(
                    f"UPDATE {DISAGREEMENTS} SET superseded_at = ?, superseded_by = 0 "
                    "WHERE number = ? AND variant = ? AND superseded_by IS NULL",
                    (ao.now_iso(), number, variant),
                )
            await conn.commit()

    async def rows(
        self, table: str, where: Mapping[str, Any] | None = None, *, current: bool = True, order_by: str = "id"
    ) -> list[dict[str, Any]]:
        conn = await self.connection()
        if current:
            return await ao.current_rows(conn, table, where, order_by=order_by)
        return await ao.history_rows(conn, table, where, order_by=order_by)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
