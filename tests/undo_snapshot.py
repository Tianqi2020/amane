"""(fork, Q627) 撤销 / 放回的通用检查: 操作前给主库各表拍快照, 操作再撤销, 两份必须一致 (允许的差异逐项列出)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from amane.db.repository import Repository

_LEDGERS = frozenset({"undo_records", "operation_log", "tasks", "task_groups", "task_links", "task_id_counter"})
"""记账表: 操作和撤销本来就往里写."""


async def snapshot(repo: Repository) -> dict[str, list[str]]:
    """各表全部行: 去掉审计时间的具体值 (只留有没有), 媒体行号换成路径 (放回可能换行号, 指向要跟着走)."""
    async with repo._session() as session:
        conn = await session.connection()
        schema = (await conn.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))).all()
        names = [
            name
            for name, sql in schema
            if not name.startswith("sqlite_") and "VIRTUAL" not in (sql or "") and "_fts" not in name
        ]
        paths = dict((await conn.execute(text("SELECT id, path FROM media_files"))).all())
        out: dict[str, list[str]] = {}
        for name in sorted(set(names) - _LEDGERS):
            rows = (await conn.execute(text(f'SELECT * FROM "{name}"'))).mappings().all()
            out[name] = sorted(_row(name, dict(row), paths) for row in rows)
        return out


def _row(table: str, row: dict[str, Any], paths: dict[int, str]) -> str:
    if table == "media_files":
        row.pop("id", None)
    for key, value in list(row.items()):
        if key.endswith("_at"):
            row[key] = value is not None
        elif key == "media_file_id" and value is not None:
            row[key] = paths.get(value, f"没有这一行: {value}")
    return json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)


def assert_restored(
    before: dict[str, list[str]],
    after: dict[str, list[str]],
    *,
    allowed: Collection[str] = (),
    columns: Mapping[str, Collection[str]] | None = None,
) -> None:
    """``allowed``: 按设计不复原的表; ``columns``: 某表里按设计会不同的列."""
    skip = columns or {}
    before, after = (
        {name: sorted(_without(row, skip.get(name, ())) for row in rows) for name, rows in side.items()}
        for side in (before, after)
    )
    changed = {
        name: {"少了": sorted(set(old) - set(after.get(name, []))), "多了": sorted(set(after.get(name, [])) - set(old))}
        for name, old in before.items()
        if name not in allowed and old != after.get(name, [])
    }
    assert changed == {}, json.dumps(changed, ensure_ascii=False)


def _without(row: str, columns: Collection[str]) -> str:
    kept = {key: value for key, value in json.loads(row).items() if key not in columns}
    return json.dumps(kept, ensure_ascii=False, sort_keys=True)
