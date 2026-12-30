"""(fork) 规则登记的重跑记录: 哪些登记 (``lineage/rule_changes.py::RULE_CHANGES``) 已经由一次跑完的重跑落到存量上.

表 ``rule_change_reruns`` 在第二层 ``lineage.db`` 里, 只追加 (``lineage/append_only.py``), 键 ``rule_change_id``; 第一次用到时建表.
只由自动重跑的调度 (``handlers/facet_rule_rerun.py`` / ``rule_rerun.py``) 读写: 据此找出还没重跑的登记, 分组里的任务做完时记下.

表 ``rule_change_first_seen`` 记这个库第一次见到某条登记的时刻, 即换上带这条规则的版本的时刻. 登记里的 ``effective_at`` 是写代码时填的, 总早于换版本;
两者之间被旧版处理过的演员只按 ``effective_at`` 挑会漏掉.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ..build_info import code_version
from . import append_only as ao
from .recompute import RUNS

if TYPE_CHECKING:
    from collections.abc import Sequence

    import aiosqlite

    from .store import LineageStore

RERUNS = "rule_change_reruns"
RERUN_COLUMNS = "rule_change_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '', task_id INTEGER"
"""``run_id`` 为空 = 库里没有影片, 没排重算直接记下."""
RERUN_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{RERUNS}_rule ON {RERUNS}(rule_change_id)",)

FIRST_SEEN = "rule_change_first_seen"
FIRST_SEEN_COLUMNS = "rule_change_id TEXT NOT NULL, seen_at TEXT NOT NULL"


async def _connection(store: LineageStore) -> aiosqlite.Connection:
    conn = await store.connection()
    await ao.ensure_table(conn, RERUNS, RERUN_COLUMNS, indexes=RERUN_INDEXES)
    await ao.ensure_table(conn, FIRST_SEEN, FIRST_SEEN_COLUMNS)
    return conn


async def first_seen_times(store: LineageStore) -> dict[str, datetime]:
    """登记编号 -> 这个库第一次见到它的时刻 (UTC). 不写记录 (表没建时会建表), 第二层库还没建时为空."""
    if not Path(store.path).exists():
        return {}
    out: dict[str, datetime] = {}
    for row in await ao.current_rows(await _connection(store), FIRST_SEEN):
        out.setdefault(str(row["rule_change_id"]), datetime.fromisoformat(str(row["seen_at"])))
    return out


async def note_first_seen(store: LineageStore, rule_ids: Sequence[str], at: datetime) -> dict[str, datetime]:
    """没记过的登记记成 ``at`` (这次启动的时刻), 记过的不改; 返回 ``rule_ids`` 各自的时刻. 第二层还没建时不建库, 都按 ``at`` 算."""
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    seen = await first_seen_times(store)
    new = [i for i in dict.fromkeys(rule_ids) if i not in seen]
    if new and Path(store.path).exists():
        await ao.append_rows(
            await _connection(store),
            FIRST_SEEN,
            [{"rule_change_id": i, "seen_at": at.isoformat()} for i in new],
            key_columns=("rule_change_id",),
            source="rule_rerun",
        )
    return {i: seen.get(i, at) for i in rule_ids}


async def rerun_rule_ids(store: LineageStore) -> set[str]:
    """已重跑过的登记编号. 第二层还没建时就是没有记录: 只读不建库 (启动时的判断、状态接口都走这里, 建出空库会让别处以为第二层可读)."""
    if not Path(store.path).exists():
        return set()
    conn = await _connection(store)
    return {str(row["rule_change_id"]) for row in await ao.current_rows(conn, RERUNS)}


async def mark_rerun(store: LineageStore, rule_ids: Sequence[str], *, run_id: str, task_id: int | None) -> None:
    if not rule_ids:
        return
    conn = await _connection(store)
    await ao.append_rows(
        conn,
        RERUNS,
        [{"rule_change_id": rule_id, "run_id": run_id, "task_id": task_id} for rule_id in dict.fromkeys(rule_ids)],
        key_columns=("rule_change_id",),
        source="rule_rerun",
    )


async def resumable_run_id(store: LineageStore, rule_ids: Sequence[str]) -> str | None:
    """替这同一批登记跑过、还没记成已重跑的那次离线重算 (被重启 / 取消打断) 的运行编号: 接着它做, 不从头再算. 没有返回 ``None``.

    只接同一份代码版本的: 代码变了, 前半段是按旧代码算的."""
    if not Path(store.path).exists():
        return None
    conn = await store.connection()
    wanted = set(rule_ids)
    for row in reversed(await ao.current_rows(conn, RUNS)):
        if row["code_version"] != code_version():
            continue
        if set(json.loads(row.get("params") or "{}").get("rule_change_ids") or []) == wanted:
            return str(row["run_id"])
    return None
