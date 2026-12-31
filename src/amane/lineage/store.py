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
import sqlite3
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import aiosqlite
import structlog

from .. import failures, task_issues  # (fork)
from ..build_info import code_version
from ..db import raw_archive
from ..store_backup import backup_if_columns_missing
from . import append_only as ao
from . import cast_changes as cc
from .recompute import RESULT_COLUMNS, RESULT_INDEXES, RESULTS, RUN_COLUMNS, RUN_INDEXES, RUNS

logger = structlog.get_logger()

LINEAGE_DB_NAME = "lineage.db"

_ROW_META_COLUMNS = frozenset({"id", *ao.COMMON_COLUMNS})
JUDGMENTS = "identity_judgments"
VERDICTS = "identity_site_verdicts"
VALUES = "field_values"
DISAGREEMENTS = "field_disagreements"
TRANSLATIONS = "translation_records"
LOCALIZED_NAMES = "localized_name_records"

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
    "conflicts_with TEXT, dimensions TEXT, basis TEXT, strength TEXT, ruling_id INTEGER, product_key TEXT, edition TEXT"
)
_APPENDED_COLUMNS: dict[str, dict[str, str]] = {
    VERDICTS: {"edition": "TEXT"},
    RESULTS: {"inputs_digest": "TEXT"},
    TRANSLATIONS: {"fallback_from": "TEXT"},
}
"""建表之后才追加的列 (旧库没有): 打开时按列名补, 只追加、不改旧行. ``edition`` 是来源选中的商品版次 (``EditionRef`` 的 JSON; 没换商品为空); 重算结果表的 ``inputs_digest`` 是算这一行时输入的摘要 (「要模型」结果的复用依据); 译文记录的 ``fallback_from`` 是备用型号作答时的主用型号."""
_VALUE_COLUMNS = (
    "judgment_id INTEGER NOT NULL, metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', "
    "task_id INTEGER, field TEXT NOT NULL, item_index INTEGER NOT NULL DEFAULT 0, item_group TEXT, "
    "value TEXT, value_hash TEXT NOT NULL, origin TEXT NOT NULL, source_key TEXT, payload_sha256 TEXT, "
    "derived_from TEXT, steps TEXT, raw_value_hash TEXT, resource_url TEXT, locked INTEGER NOT NULL DEFAULT 0, before_value TEXT"
)
_TRANSLATION_COLUMNS = (
    "judgment_id INTEGER NOT NULL, metadata_id INTEGER, number TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', "
    "task_id INTEGER, field TEXT NOT NULL, item_index INTEGER NOT NULL DEFAULT 0, target TEXT, input_sha256 TEXT, "
    "source_key TEXT, payload_sha256 TEXT, prompt_sha256 TEXT, model TEXT, model_basis TEXT, output TEXT, "
    "output_sha256 TEXT, cache_hit INTEGER, translated_at TEXT, retry_strategy TEXT"
)
_LOCALIZED_NAME_COLUMNS = (
    "kind TEXT NOT NULL, source_key TEXT NOT NULL, source_text TEXT NOT NULL, target TEXT NOT NULL, "
    "value TEXT, origin TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT, attempts INTEGER"
)
"""名称中文版每次值变化一行 (取代键 ``(kind, source_key, target)``); 主库 ``localized_names`` 只存当前值 (``amane.localized_names``)."""
_REPAIRS_DDL = (
    "CREATE TABLE IF NOT EXISTS lineage_repairs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, applied_at TEXT NOT NULL, rows INTEGER NOT NULL, "
    "code_version TEXT NOT NULL, detail TEXT)"
)
"""存量就地补正的记录 (不是只追加表): 每次补正一行, 记名字、时间、行数与代码版本."""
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
    """快照内容的哈希, 即第一层归档的口径 (``db.raw_archive.payload_sha256``, 内部已去掉 ``_`` 开头的标记键)."""
    return raw_archive.payload_sha256(snapshot)


def dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _drop_none(row: Mapping[str, Any]) -> dict[str, Any]:
    """行里显式为空的 ``metadata_id`` 不盖掉判定上的; 其它键原样 (number / variant 以判定为准, 见调用处)."""
    out = {k: v for k, v in row.items() if not (k == "metadata_id" and v is None)}
    out.pop("number", None)
    out.pop("variant", None)
    return out


def _child_of(current: Sequence[Mapping[str, Any]], number: str, variant: str) -> dict[str, Any]:
    """(fork) 挂在当前判定下的子行要带的列: 番号、版本, 判定记着条目 id 的一并带上 (不靠下次启动回填)."""
    child: dict[str, Any] = {"number": number, "variant": variant}
    if current and current[0]["metadata_id"] is not None:
        child["metadata_id"] = current[0]["metadata_id"]
    return child


async def _ensure_appended_columns(conn: aiosqlite.Connection) -> None:
    for table, columns in _APPENDED_COLUMNS.items():
        async with conn.execute(f"PRAGMA table_info({ao._ident(table)})") as cur:
            have = {row[1] for row in await cur.fetchall()}
        for column, sql_type in columns.items():
            if column not in have:
                try:
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {ao._ident(column)} {sql_type}")
                except sqlite3.OperationalError as exc:
                    # 另一个连接 (别的进程同时打开同一个库) 刚把这一列加上: 目的已达到.
                    if "duplicate column name" not in str(exc).lower():
                        raise
    await conn.commit()


async def _backfill_child_metadata_id(conn: aiosqlite.Connection) -> None:
    """Q154 存量: 子表 ``metadata_id`` 为空的行按所属判定补上 (只补空值, 不改已有值).

    (fork) 先建只含空值行的部分索引: 没有它时每次启动都要扫整张子表, 而要补的行通常是 0. 写入时
    ``metadata_id`` 为空的行才进这个索引, 平时几乎不用维护; 升级后第一次打开要扫一遍子表建它.
    """
    for table in (VERDICTS, VALUES):
        await conn.execute(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_metadata_missing ON {table}(judgment_id) WHERE metadata_id IS NULL"
        )
        await conn.execute(
            f"UPDATE {table} SET metadata_id = (SELECT j.metadata_id FROM {JUDGMENTS} j WHERE j.id = {table}.judgment_id) "
            f"WHERE metadata_id IS NULL AND EXISTS (SELECT 1 FROM {JUDGMENTS} j WHERE j.id = {table}.judgment_id "
            "AND j.metadata_id IS NOT NULL)"
        )
    await conn.commit()


def _not_in(column: str, values: Collection[str]) -> tuple[str, list[str]]:
    """``AND column NOT IN (...)`` 子句与参数; ``values`` 为空时不加条件 (``NOT IN (NULL)`` 对每一行都不成立, 会一行也取代不了)."""
    if not values:
        return "", []
    ordered = sorted(values)
    return f" AND {column} NOT IN ({','.join('?' * len(ordered))})", ordered


async def _actor_rows(conn: aiosqlite.Connection, number: str, variant: str) -> list[dict[str, Any]]:
    """(fork, Q336) 这部片现行的演员取值行, 按名单顺序."""
    rows = await ao.current_rows(conn, VALUES, {"number": number, "variant": variant, "field": "actors"})
    return sorted(rows, key=lambda r: (r["item_index"], r["id"]))


def _cast_names(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    names: list[str] = []
    for row in rows:
        try:
            value = json.loads(row["value"]) if row.get("value") is not None else None
        except ValueError:
            value = row["value"]
        if isinstance(value, str):
            names.append(value)
    return names


async def _write_cast(
    conn: aiosqlite.Connection,
    cast: cc.CastWrite,
    *,
    metadata_id: int | None,
    number: str,
    variant: str,
    judgment_id: int,
    task_id: int | None,
    source: str,
    decided_by: str,
    prior: Sequence[Mapping[str, Any]],
    new_ids: Sequence[int],
    links_only: bool = False,
) -> None:
    """(fork, Q336) 在调用方的事务里算演员表前后差并写 ``cast_changes`` (不提交).

    改前名单取 ``cast.before``, 为 None 时取 ``prior`` (取代前的现行演员行, 演员 id 不知道). 解释器抛异常时照原样写;
    整个记录写失败只回滚到保存点 (调用方的判定 / 取值记录照写), 记一笔丢失.
    """
    before = cast.before if cast.before is not None else [cc.CastMember(name) for name in _cast_names(prior)]
    changes = cc.diff_cast(
        before,
        cast.after,
        metadata_id=metadata_id,
        number=number,
        variant=variant,
        renames=cast.renames,
        links_known=cast.links_known,
    )
    if not changes:
        return
    if cast.annotate is not None:
        try:
            changes = list(cast.annotate(changes))
        except Exception as exc:
            logger.error("cast change explain failed", number=number, exc_info=True)
            failures.lost("lineage_cast_explain", "演员表改动的原因没记下", exc)
    try:
        await conn.execute("SAVEPOINT cast_changes_write")
        try:
            if links_only:  # 只改了演员连接, 没有新的演员行可锚: 用时间, 同一人来回改挂不撞键
                occurred = ao.now_iso()
                anchor = f"relink@{occurred}"
            elif new_ids:
                first = min(new_ids)
                async with conn.execute(f"SELECT created_at FROM {VALUES} WHERE id = ?", (first,)) as cur:
                    found = await cur.fetchone()
                occurred = str(found[0]) if found else ao.now_iso()
                anchor = cc.values_anchor(first)
            else:
                occurred = ao.now_iso()
                first = min((int(r["id"]) for r in prior), default=0)
                # 没有被取代的行可锚 (这部片没有演员取值记录) 时带上时间, 免得两次清空撞成同一事件
                anchor = cc.emptied_anchor(first) if first else f"{cc.emptied_anchor(0)}@{occurred}"
            trigger_task = cast.trigger.task_id if cast.trigger else None
            filled = [
                replace(
                    change,
                    judgment_id=judgment_id,
                    task_id=task_id if task_id is not None else trigger_task,
                    triggered_by=cast.trigger,
                    certainty=cast.certainty,
                    source=source,
                    decided_by=decided_by,
                    occurred_at=occurred,
                    anchor=anchor,
                    reason_text=change.reason_text
                    or cc.render_reason_text(
                        change.reason,
                        person=change.person,
                        person_before=change.person_before or change.person,
                        decided_by=decided_by,
                    ),
                )
                for change in changes
            ]
            await cc.record_cast_changes(conn, filled, commit=False)
        except Exception:
            await conn.execute("ROLLBACK TO cast_changes_write")
            await conn.execute("RELEASE cast_changes_write")
            raise
        await conn.execute("RELEASE cast_changes_write")
    except Exception as exc:
        logger.error("cast change record failed", number=number, exc_info=True)
        failures.lost("lineage_cast", "演员表改动记录没写进第二层", exc, count=len(changes))


class LineageStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件.

    ``read_only`` (离线重算子进程用): 连接开 ``query_only``, 不建表、不补列、不回填 — 表由服务进程建好;
    回填要扫整张 ``field_values`` 并在这期间拿着写锁, 几个子进程同时打开会互相等到超时, 也会挡住服务进程的刮削写入.
    """

    def __init__(self, db_path: Path | str, *, read_only: bool = False) -> None:
        self._db_path = str(db_path)
        self._read_only = read_only
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def path(self) -> str:
        return self._db_path

    async def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None and self._read_only:
                    conn = await aiosqlite.connect(self._db_path)
                    await conn.execute("PRAGMA query_only=ON")
                    self._conn = conn
                if self._conn is None:
                    # (fork) 旧库要补列: 先备份, 做不成就不打开
                    await asyncio.to_thread(backup_if_columns_missing, self._db_path, _APPENDED_COLUMNS)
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
                    await ao.ensure_table(
                        conn,
                        TRANSLATIONS,
                        _TRANSLATION_COLUMNS,
                        indexes=(
                            f"CREATE INDEX IF NOT EXISTS ix_{TRANSLATIONS}_number ON {TRANSLATIONS}(number, variant, field)",
                            f"CREATE INDEX IF NOT EXISTS ix_{TRANSLATIONS}_judgment ON {TRANSLATIONS}(judgment_id)",
                        ),
                    )
                    await ao.ensure_table(
                        conn,
                        LOCALIZED_NAMES,
                        _LOCALIZED_NAME_COLUMNS,
                        indexes=(
                            f"CREATE INDEX IF NOT EXISTS ix_{LOCALIZED_NAMES}_key ON {LOCALIZED_NAMES}(kind, source_key, target)",
                        ),
                    )
                    await ao.ensure_table(conn, RUNS, RUN_COLUMNS, indexes=RUN_INDEXES)  # 离线重算 (RECOMPUTE)
                    await ao.ensure_table(conn, RESULTS, RESULT_COLUMNS, indexes=RESULT_INDEXES)
                    await cc.ensure_cast_tables(conn)  # (fork, Q336) 演员表改动记录
                    await _ensure_appended_columns(conn)
                    await _backfill_child_metadata_id(conn)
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
        translations: Sequence[Mapping[str, Any]] = (),
        keep_translation_fields: Collection[str] = (),
        cast: cc.CastWrite | None = None,
    ) -> int:
        """一次判定连同逐站结论、字段取值与译文记录一起写 (一个事务, 任一步失败整体回滚); 同一部片原先当前的判定与字段取值被取代.
        译文记录 (``translation_records``) 按字段取代: 这次没有译文的字段, 旧的译文记录也标为被取代 (``keep_translation_fields`` 里范围外保持原值的字段除外). 返回判定 id.

        ``cast`` (fork, Q336): 演员表写入上下文 (``lineage.cast_changes.CastWrite``); 同一事务里算前后差写 ``cast_changes``
        (记录写失败只回滚记录本身, 判定照写)."""
        conn = await self.connection()
        number, variant = str(judgment["number"]), str(judgment.get("variant") or "")
        # 逐站结论与字段取值带上判定的条目 id (Q154: 原先只有判定表有, 两张子表全空).
        child = {"number": number, "variant": variant, "metadata_id": judgment.get("metadata_id")}
        async with self._lock:
            try:
                prior = await _actor_rows(conn, number, variant) if cast is not None else []  # (fork, Q336) 取代之前读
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
                        {**child, **_drop_none(row), "judgment_id": judgment_id},
                        source=source,
                        decided_by=decided_by,
                        commit=False,
                    )
                value_ids = await ao.append_rows(
                    conn,
                    VALUES,
                    [{**child, **_drop_none(row), "judgment_id": judgment_id} for row in values],
                    key_columns=("number", "variant", "field"),
                    source=source,
                    decided_by=decided_by,
                    commit=False,
                )
                await ao.append_rows(
                    conn,
                    TRANSLATIONS,
                    [{**child, **_drop_none(row), "judgment_id": judgment_id} for row in translations],
                    key_columns=("number", "variant", "field"),
                    source=source,
                    decided_by=decided_by,
                    commit=False,
                )
                kept = {str(row["field"]) for row in translations} | set(keep_translation_fields)
                not_kept, kept_args = _not_in("field", kept)
                await conn.execute(
                    f"UPDATE {TRANSLATIONS} SET superseded_at = ?, superseded_by = 0 WHERE number = ? AND variant = ? "
                    f"AND superseded_by IS NULL AND judgment_id <> ?{not_kept}",
                    [ao.now_iso(), number, variant, judgment_id, *kept_args],
                )
                # 这次没有取值的字段 (值变空了): 旧行也要标为被取代, 否则自检会把过期的值当成当前来源.
                present = {str(row["field"]) for row in values}
                stamp = ao.now_iso()
                not_present, present_args = _not_in("field", present)
                await conn.execute(
                    f"UPDATE {VALUES} SET superseded_at = ?, superseded_by = 0 WHERE number = ? AND variant = ? "
                    f"AND superseded_by IS NULL AND judgment_id <> ?{not_present}",
                    [stamp, number, variant, judgment_id, *present_args],
                )
                if cast is not None:  # (fork, Q336)
                    actor_ids = [i for i, row in zip(value_ids, values, strict=True) if row["field"] == "actors"]
                    await _write_cast(
                        conn,
                        cast,
                        metadata_id=judgment.get("metadata_id"),
                        number=number,
                        variant=variant,
                        judgment_id=judgment_id,
                        task_id=judgment.get("task_id"),
                        source=source,
                        decided_by=decided_by,
                        prior=prior,
                        new_ids=actor_ids,
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return judgment_id

    async def record_translations(
        self,
        number: str,
        variant: str,
        field: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        source: str,
        note: str | None = None,
    ) -> int | None:
        """存量补记: 一个字段的译文记录 (``record_translation_batch`` 的单条版本)."""
        return (await self.record_translation_batch([(number, variant, field, rows, note)], source=source))[0]

    async def record_translation_batch(
        self,
        items: Sequence[tuple[str, str, str, Sequence[Mapping[str, Any]], str | None]],
        *,
        source: str,
    ) -> list[int | None]:
        """存量补记一批 ``(番号, variant, 字段, 译文记录, 备注)``, 一个事务提交 (一页一次, 不逐条提交); 译文记录挂在这部片当前判定下
        (没有判定记 0); 这个字段已有当前记录时不动. 返回每项写入的行数 (幂等: 已记录的为 0).
        整批失败 (某一行写不进去) 时回滚, 退回逐项各自提交: 坏的那项记 error 与任务问题、返回 ``None`` (与「已记录过」的 0 区分), 其余照写."""
        written: list[int | None] = []
        try:
            written.extend(await self._write_translation_items(items, source=source))
            return written
        except Exception as exc:
            if len(items) <= 1:
                return [self._translation_failed(item, exc) for item in items]
        for item in items:
            try:
                written.extend(await self._write_translation_items([item], source=source))
            except Exception as exc:
                written.append(self._translation_failed(item, exc))
        return written

    @staticmethod
    def _translation_failed(
        item: tuple[str, str, str, Sequence[Mapping[str, Any]], str | None], exc: Exception
    ) -> None:
        """(fork) 一项译文记录写不进去: 记 error 与任务问题."""
        logger.error("translation backfill item failed", number=item[0], field=item[2], exc_info=exc)
        task_issues.warn("补记译文来历", item[0], exc)

    async def _write_translation_items(
        self,
        items: Sequence[tuple[str, str, str, Sequence[Mapping[str, Any]], str | None]],
        *,
        source: str,
    ) -> list[int]:
        conn = await self.connection()
        written: list[int] = []
        async with self._lock:
            try:
                for number, variant, field, rows, note in items:
                    if await ao.current_rows(
                        conn, TRANSLATIONS, {"number": number, "variant": variant, "field": field}
                    ):
                        written.append(0)
                        continue
                    current = await ao.current_rows(conn, JUDGMENTS, {"number": number, "variant": variant})
                    judgment_id = int(current[0]["id"]) if current else 0
                    child = _child_of(current, number, variant)
                    ids = await ao.append_rows(
                        conn,
                        TRANSLATIONS,
                        [{**child, **_drop_none(row), "judgment_id": judgment_id, "field": field} for row in rows],
                        key_columns=("number", "variant", "field"),
                        source=source,
                        note=note,
                        commit=False,
                    )
                    written.append(len(ids))
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return written

    async def record_localized_names(
        self, rows: Sequence[Mapping[str, Any]], *, source: str, decided_by: str | None = None
    ) -> int:
        """名称中文版的变化留痕: 每行取代同 ``(kind, source_key, target)`` 的旧行 (值删掉时 ``value`` 为空). 一个事务提交, 返回写入行数."""
        if not rows:
            return 0
        conn = await self.connection()
        async with self._lock:
            try:
                for row in rows:
                    await ao.append_row(
                        conn,
                        LOCALIZED_NAMES,
                        row,
                        key={"kind": row["kind"], "source_key": row["source_key"], "target": row["target"]},
                        source=source,
                        decided_by=decided_by,
                        commit=False,
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return len(rows)

    async def repair_applied(self, name: str) -> bool:
        """(fork) ``lineage_repairs`` 里有没有这个名字的记录 (一次性补正做过没有)."""
        conn = await self.connection()
        async with self._lock:
            await conn.execute(_REPAIRS_DDL)
            async with conn.execute("SELECT 1 FROM lineage_repairs WHERE name = ? LIMIT 1", (name,)) as cur:
                return await cur.fetchone() is not None

    async def record_repair(self, name: str, rows: int, detail: Mapping[str, Any]) -> None:
        """(fork) 记一次补正: 名字、时间、行数、代码版本与明细."""
        conn = await self.connection()
        async with self._lock:
            await conn.execute(_REPAIRS_DDL)
            await conn.execute(
                "INSERT INTO lineage_repairs (name, applied_at, rows, code_version, detail) VALUES (?, ?, ?, ?, ?)",
                (name, ao.now_iso(), rows, code_version(), json.dumps(detail, ensure_ascii=False)),
            )
            await conn.commit()

    async def repair_group_payload_sha(self) -> int:
        """W15 存量: 按组记的字段 (``item_group`` 形如 ``r18dev:jp``) 来源行的快照哈希漏写了: 取同一判定里 ``site_key = item_group`` 的逐站结论上的哈希补回.
        就地补一个漏写的指针, 不改任何值; 当前行与历史行都补. 结果记在 ``lineage_repairs`` (名字 ``group_payload_sha``), 重复跑为 0 行. 返回补了几行."""
        conn = await self.connection()
        async with self._lock:
            await conn.execute(_REPAIRS_DDL)
            cur = await conn.execute(
                f"UPDATE {VALUES} SET payload_sha256 = ("
                f" SELECT v.payload_sha256 FROM {VERDICTS} v"
                f" WHERE v.judgment_id = {VALUES}.judgment_id AND v.site_key = {VALUES}.item_group"
                " AND v.payload_sha256 IS NOT NULL LIMIT 1)"
                f" WHERE origin = 'site' AND payload_sha256 IS NULL AND item_group IS NOT NULL AND source_key IS NOT NULL"
                f" AND substr(item_group, 1, length(source_key) + 1) = source_key || ':'"
                f" AND EXISTS (SELECT 1 FROM {VERDICTS} v WHERE v.judgment_id = {VALUES}.judgment_id"
                f" AND v.site_key = {VALUES}.item_group AND v.payload_sha256 IS NOT NULL)"
            )
            rows = max(0, cur.rowcount)
            await conn.execute(
                "INSERT INTO lineage_repairs (name, applied_at, rows, code_version, detail) VALUES (?, ?, ?, ?, ?)",
                (
                    "group_payload_sha",
                    ao.now_iso(),
                    rows,
                    code_version(),
                    "按组字段来源行补快照哈希 (同判定下 site_key = item_group 的逐站结论)",
                ),
            )
            await conn.commit()
            return rows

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
        cast: cc.CastWrite | None = None,
        metadata_id: int | None = None,
    ) -> None:
        """非刮削入口 (手改、批量改名...) 的字段取值记录: 只取代这几个字段原先当前的行, 沿用当前判定 id (没有则 0) 与它的条目 id.

        ``fields`` 里这次值变空的字段也要取代旧行, 所以不能只看 ``rows``. ``cast`` (fork, Q336): ``fields`` 含 ``actors`` 时
        在同一事务里算前后差写 ``cast_changes``; ``metadata_id`` 是改动记录用的影片 id (当前判定没记 id 时用它).
        """
        conn = await self.connection()
        async with self._lock:
            try:
                current = await ao.current_rows(conn, JUDGMENTS, {"number": number, "variant": variant})
                judgment_id = int(current[0]["id"]) if current else 0
                child = _child_of(current, number, variant)
                prior = await _actor_rows(conn, number, variant) if cast is not None and "actors" in fields else []
                actor_ids: list[int] = []
                for name in fields:
                    batch = [
                        {**child, **_drop_none(row), "judgment_id": judgment_id} for row in rows if row["field"] == name
                    ]
                    if batch:
                        ids = await ao.append_rows(
                            conn,
                            VALUES,
                            batch,
                            key_columns=("number", "variant", "field"),
                            source=source,
                            decided_by=decided_by,
                            note=note,
                            commit=False,
                        )
                        if name == "actors":
                            actor_ids = ids
                    else:
                        await conn.execute(
                            f"UPDATE {VALUES} SET superseded_at = ?, superseded_by = 0 "
                            "WHERE number = ? AND variant = ? AND field = ? AND superseded_by IS NULL",
                            (ao.now_iso(), number, variant, name),
                        )
                if cast is not None and "actors" in fields:  # (fork, Q336)
                    await _write_cast(
                        conn,
                        cast,
                        metadata_id=metadata_id if metadata_id is not None else child.get("metadata_id"),
                        number=number,
                        variant=variant,
                        judgment_id=judgment_id,
                        task_id=cast.trigger.task_id if cast.trigger else None,
                        source=source,
                        decided_by=decided_by,
                        prior=prior,
                        new_ids=actor_ids,
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def record_cast_links(
        self,
        number: str,
        variant: str,
        cast: cc.CastWrite,
        *,
        metadata_id: int | None,
        source: str,
        decided_by: str = "system",
    ) -> None:
        """(fork, Q336) 只改了演员连接、名单写法没变: 不写字段取值行, 只记 ``cast_changes`` (沿用当前判定 id)."""
        conn = await self.connection()
        async with self._lock:
            try:
                current = await ao.current_rows(conn, JUDGMENTS, {"number": number, "variant": variant})
                await _write_cast(
                    conn,
                    cast,
                    metadata_id=metadata_id,
                    number=number,
                    variant=variant,
                    judgment_id=int(current[0]["id"]) if current else 0,
                    task_id=cast.trigger.task_id if cast.trigger else None,
                    source=source,
                    decided_by=decided_by,
                    prior=[],
                    new_ids=[],
                    links_only=True,
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def record_cast_changes(self, changes: Sequence[cc.CastChange]) -> cc.WriteOutcome:
        """(fork, Q336) 名单写入之外的演员表改动 (共演记录状态变化等): 带锁追加, 一个事务."""
        conn = await self.connection()
        async with self._lock:
            try:
                outcome = await cc.record_cast_changes(conn, changes, commit=False)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return outcome

    async def record_user_decision(
        self,
        number: str,
        variant: str,
        *,
        metadata_id: int | None,
        decision: str,
        released_sites: Sequence[str] = (),
        review_id: int | None = None,
        note: str | None = None,
        decided_by: str = "user",
    ) -> int:
        """用户在身份待审上点了「是网上那部」「是旧 NFO 那部」「撤销」「按现规则重判」: 追加一条判定 (``decided_by`` 记谁点的: ``ui`` / ``api`` / ``thread:<名字>``, 默认 ``user``), 取代当前判定.

        逐站结论沿用当前判定, 只把点击放行的站标成 ``released`` (撤销则把这些站还原成放行前的结论 ``excluded``); 字段取值行不动 (仍指向它当时的判定), 用户的选择以这条记录为准; ``identity_reviews.resolution`` 同一刻写入、保持一致, 由自检核对两边.
        返回新判定 id; 没有当前判定时只写一条空判定 (之后第一次刮削会取代它).
        """
        conn = await self.connection()
        async with self._lock:
            try:
                current = await ao.current_rows(conn, JUDGMENTS, {"number": number, "variant": variant})
                old = current[0] if current else None
                base = (
                    {
                        k: old[k]
                        for k in (
                            "task_id",
                            "media_file_id",
                            "file_duration_s",
                            "tol_percent",
                            "tol_minutes",
                            "witness_strength",
                            "witness_note",
                            "main_sites",
                            "settled",
                            "settings_fingerprint",
                        )
                    }
                    if old
                    else {}
                )
                judgment_id = await ao.append_row(
                    conn,
                    JUDGMENTS,
                    {
                        **base,
                        "metadata_id": metadata_id,
                        "number": number,
                        "variant": variant,
                        "witness_decision": f"user_{decision}",
                        "review_id": review_id,
                    },
                    key={"number": number, "variant": variant},
                    source="user_resolve",
                    decided_by=decided_by,
                    note=note,
                    commit=False,
                )
                if old is not None:
                    released = set(released_sites)
                    for row in await ao.current_rows(conn, VERDICTS, {"judgment_id": old["id"]}):
                        site = str(row["site_key"]).split(":", 1)[0]
                        verdict = row["verdict"]
                        if decision == "online" and site in released:
                            verdict = "released"
                        elif decision == "undo" and site in released:
                            verdict = "excluded"
                        copy = {k: v for k, v in row.items() if k not in _ROW_META_COLUMNS}
                        await ao.append_row(
                            conn,
                            VERDICTS,
                            {**copy, "verdict": verdict, "judgment_id": judgment_id},
                            source="user_resolve",
                            decided_by=decided_by,
                            commit=False,
                        )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return judgment_id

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
            try:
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
            except Exception:
                await conn.rollback()
                raise

    async def current_translations(self, number: str, variant: str) -> list[dict[str, Any]]:
        """这部片现行的译文记录 (只读): 字段、输入哈希、输出、模型、译文时间. 判断「原文有没有变」用 (``model_basis`` 是译文等级), 见 ``llm/translator.py::prior_translations``."""
        conn = await self.connection()
        async with conn.execute(
            f"SELECT field, input_sha256, output, model, model_basis, translated_at, fallback_from FROM {TRANSLATIONS}"
            " WHERE number = ? AND variant = ? AND superseded_by IS NULL AND input_sha256 IS NOT NULL AND output IS NOT NULL"
            " ORDER BY +id",  # ``+id``: 走番号索引, 同 ``append_only._select``
            (number, variant),
        ) as cur:
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) async for row in cur]

    async def rows(
        self, table: str, where: Mapping[str, Any] | None = None, *, current: bool = True, order_by: str = "id"
    ) -> list[dict[str, Any]]:
        conn = await self.connection()
        if current:
            return await ao.current_rows(conn, table, where, order_by=order_by)
        return await ao.history_rows(conn, table, where, order_by=order_by)

    async def check_writable(self) -> None:
        """(fork) 能拿到写事务才算可写; 打不开、只读、锁着抛异常. 删除弃置片数据前先问一次."""
        if self._read_only:
            raise RuntimeError("第二层是只读打开的")
        conn = await self.connection()
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.rollback()

    async def delete_film_records(
        self,
        films: Iterable[tuple[int, str, str]],
        *,
        before: Mapping[int, str] | None = None,
        keep: Callable[[dict[str, list[dict[str, Any]]]], Awaitable[None]] | None = None,
    ) -> int:
        """(fork) 删掉这些影片名下的第二层记录, 返回删掉的行数. ``films`` 是 ``(影片 id, 番号, 版本)``.

        第二层平时只追加、不删行; 这是唯一的例外, 只给「删除弃置片的数据」用 (用户 12-21 批准).
        带 ``number`` / ``variant`` 的表按番号 (原样与大写) 与版本走索引, 再筛 ``metadata_id`` 等于这部片或为空
        (改动记录不带 id); 条目的 (番号, 版本) 唯一, 同号的别的版本不会被误删. 批量行 (番号 ``*``)、不属于影片的表不碰.
        """
        wanted = sorted({(int(i), str(n), str(v)) for i, n, v in films})
        if not wanted:
            return 0
        conn = await self.connection()
        removed = 0
        doomed: list[tuple[str, str, list[Any]]] = []
        async with self._lock:
            try:
                async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
                    tables = [row[0] async for row in cur]
                for table in tables:
                    if not ao.is_identifier(table):
                        continue
                    async with conn.execute(f"PRAGMA table_info({table})") as cur:
                        columns = {row[1] async for row in cur}
                    if not {"number", "variant"} <= columns:
                        continue
                    guard = " AND (metadata_id = ? OR metadata_id IS NULL)" if "metadata_id" in columns else ""
                    for film_id, number, variant in wanted:
                        args: list[Any] = [number, number.upper(), variant]
                        if guard:
                            args.append(film_id)
                        cutoff = ""
                        if before is not None and film_id in before:  # 同号又有片了: 只删删除之前写的行
                            cutoff = " AND julianday(created_at) < julianday(?)"
                            args.append(before[film_id])
                        doomed.append((table, f"number IN (?, ?) AND variant = ?{guard}{cutoff}", args))
                if keep is not None:  # (fork) 修改记录: 删之前把要删的行交出去
                    rows: dict[str, list[dict[str, Any]]] = {}
                    for table, where, args in doomed:
                        async with conn.execute(f"SELECT * FROM {table} WHERE {where}", args) as cur:
                            names = [d[0] for d in cur.description]
                            found = [dict(zip(names, row, strict=True)) async for row in cur]
                        if found:
                            rows.setdefault(table, []).extend(found)
                    if rows:
                        await keep(rows)
                for table, where, args in doomed:
                    result = await conn.execute(f"DELETE FROM {table} WHERE {where}", args)
                    removed += max(result.rowcount, 0)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return removed

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
