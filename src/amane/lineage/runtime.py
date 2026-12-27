"""进程级的第二层入口: 当前的 ``LineageStore`` 与 ``lineage_write`` 范围结束时的写入."""

from __future__ import annotations

import structlog

from .. import failures, operator_context
from ..observability import get_task_id
from .guard import Scope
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
