"""名称中文版的第二层留痕: 主库每次写入真有变化的行, 在 ``lineage.db`` 追加一行 (取代同键旧行); 读不到第二层时只记 warning, 不挡写库."""

from __future__ import annotations

from collections.abc import Sequence

import structlog

from .. import failures, operator_context  # (fork)
from ..db.localized_name_models import LocalizedName
from ..lineage import runtime as lineage_runtime

logger = structlog.get_logger()

__all__ = ["record_changes", "record_removed"]


def _row(row: LocalizedName, *, removed: bool = False) -> dict[str, object]:
    return {
        "kind": str(row.kind),
        "source_key": row.source_key,
        "source_text": row.source_text,
        "target": row.target,
        "value": None if removed else row.value,
        "origin": str(row.origin),
        "status": "removed" if removed else str(row.status),
        "evidence": dict(row.evidence or {}),
        "attempts": row.attempts,
    }


async def _write(rows: list[dict[str, object]], *, source: str, decided_by: str | None) -> None:
    decided_by = operator_context.or_current(decided_by) if decided_by is not None else None
    store = lineage_runtime.get_store()
    if store is None or not rows:
        return
    try:
        with failures.watch("localized_name_record", "本地化名字的来历没记下"):
            await store.record_localized_names(rows, source=source, decided_by=decided_by)
    except Exception:
        logger.warning("localized name lineage write failed", rows=len(rows), exc_info=True)


async def record_changes(rows: Sequence[LocalizedName], *, source: str, decided_by: str | None = "system") -> None:
    await _write([_row(r) for r in rows], source=source, decided_by=decided_by)


async def record_removed(row: LocalizedName, *, source: str, decided_by: str | None = "user") -> None:
    await _write([_row(row, removed=True)], source=source, decided_by=decided_by)
