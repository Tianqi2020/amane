"""(fork) 规则登记的重跑记录: 哪些登记 (``lineage/rule_changes.py::RULE_CHANGES``) 已经由一次跑完的离线重算落到存量上.

表 ``rule_change_reruns`` 在第二层 ``lineage.db`` 里, 只追加 (``lineage/append_only.py``), 键 ``rule_change_id``; 第一次用到时建表.
只由 ``handlers/rule_rerun.py`` 读写: 启动时据此找出还没重跑的登记, 重算跑完时记下.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from . import append_only as ao

if TYPE_CHECKING:
    from collections.abc import Sequence

    import aiosqlite

    from .store import LineageStore

RERUNS = "rule_change_reruns"
RERUN_COLUMNS = "rule_change_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '', task_id INTEGER"
"""``run_id`` 为空 = 库里没有影片, 没排重算直接记下."""
RERUN_INDEXES = (f"CREATE INDEX IF NOT EXISTS ix_{RERUNS}_rule ON {RERUNS}(rule_change_id)",)


async def _connection(store: LineageStore) -> aiosqlite.Connection:
    conn = await store.connection()
    await ao.ensure_table(conn, RERUNS, RERUN_COLUMNS, indexes=RERUN_INDEXES)
    return conn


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
