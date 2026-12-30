"""进程级的第二层入口: 当前的 ``LineageStore`` 与 ``lineage_write`` 范围结束时的写入."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import structlog

from .. import failures, operator_context
from ..observability import get_task_id
from .cast_changes import CastChange, CastNote, Reason
from .guard import Scope, current_scope
from .rows import expand, value_row
from .store import LineageStore, dumps

logger = structlog.get_logger()

_store: LineageStore | None = None


def set_store(store: LineageStore | None) -> None:
    global _store
    _store = store


def get_store() -> LineageStore | None:
    return _store


async def flush_scope(sc: Scope) -> None:
    """把范围里的改动写成第二层记录 (``origin`` 即来源类别). 写失败只记 error, 不影响业务."""
    store = _store
    if store is None:
        return
    decided_by = operator_context.or_current(sc.decided_by)  # (fork)
    try:
        for (number, variant), changed in sc.changes.items():
            before = sc.before.get((number, variant), {})
            override = sc.overrides.get((number, variant), {})
            rows = []
            for name, value in changed.items():
                extra = {"origin": sc.origin, "locked": 0, "task_id": get_task_id(), **override.get(name, {})}
                for index, group, item in expand(name, value):
                    rows.append(
                        value_row(
                            name,
                            index,
                            group,
                            item,
                            before_value=dumps(before[name]) if index == 0 and name in before else None,
                            **extra,
                        )
                    )
            await store.record_changes(
                number, variant, rows, fields=list(changed), source=sc.origin, decided_by=decided_by, note=sc.note
            )
        if sc.bulk:
            rows = [
                value_row(name, index, group, item, origin=sc.origin, locked=0, task_id=get_task_id())
                for name, value in sc.bulk.items()
                for index, group, item in expand(name, value)
            ]
            await store.record_changes(
                "*", "", rows, fields=list(sc.bulk), source=sc.origin, decided_by=decided_by, note=sc.note
            )
    except Exception as exc:
        logger.error("lineage record failed", origin=sc.origin, exc_info=True)
        failures.lost("lineage_record", "字段改动记录没写进第二层", exc)  # (fork)


def annotate_cast(
    number: str | None = None,
    variant: str = "",
    *,
    reason: Reason | str | None = None,
    refs: Mapping[str, Any] | None = None,
    renames: Mapping[str, str] | None = None,
) -> None:
    """(fork, Q336) ``lineage_entry`` 仓库函数在范围里补上演员表改动的原因与引用 (``actor_corrections.id``、旧名 → 新名、拆分计划编号...),
    ``flush_scope`` 算演员表前后差时用 (S1 接上; 在那之前只记不用, 不改现有行为). ``number`` 为 None 时对范围里所有片.
    同一片多次调用: ``reason`` 以后一次给的为准, ``refs`` / ``renames`` 合并. 不在范围里时什么也不做."""
    sc = current_scope()
    if sc is None:
        return
    key = ("*", "") if number is None else (number, variant or "")
    note = sc.cast_notes.setdefault(key, CastNote())
    if reason is not None:
        note.reason = str(reason)
    note.refs.update(refs or {})
    note.renames.update(renames or {})


async def record_cast_changes(changes: Sequence[CastChange]) -> None:
    """(fork, Q336) 范围外的演员表改动 (共演记录状态变化等) 写进 ``cast_changes``: 写失败只记 error, 不挡业务.

    S1 实现 (经 ``LineageStore`` 带锁的写法调 ``cast_changes.record_cast_changes``); 在那之前是空操作, 调用方 (S3) 可以先接上."""
    del changes
