"""(fork) 撤销的不变量: 一次操作碰过的所有表和文件, 撤销后全部放回.

用法: ``before = await snapshot(repo, 片库根, ...)`` → 操作 → 撤销 → ``await assert_all_back(repo, before, 片库根, ...)``.
逐表逐行比 (不挑表), 所以新加的关联表漏进撤销记录时这里会红. 只略过撤销记录自己的表和写入时间一类的簿记列.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from amane.db.repository import Repository

_OWN_TABLES = frozenset({"undo_records", "sqlite_sequence", "alembic_version"})
_BOOKKEEPING = frozenset({"updated_at"})


@dataclass(frozen=True)
class Snapshot:
    tables: dict[str, list[str]]
    files: dict[str, str]


async def snapshot(repo: Repository, *roots: Path) -> Snapshot:
    tables: dict[str, list[str]] = {}
    async with repo._session() as session:
        conn = await session.connection()
        names = await conn.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL%'")
        )
        for [name] in names.all():
            if name in _OWN_TABLES:
                continue
            rows = (await conn.execute(text(f'SELECT * FROM "{name}"'))).mappings().all()
            tables[name] = sorted(repr({k: v for k, v in row.items() if k not in _BOOKKEEPING}) for row in rows)
    files = {
        f"{index}/{path.relative_to(root).as_posix()}": hashlib.sha256(path.read_bytes()).hexdigest()
        for index, root in enumerate(roots)
        for path in root.rglob("*")
        if path.is_file()
    }
    return Snapshot(tables, files)


async def assert_all_back(repo: Repository, before: Snapshot, *roots: Path) -> None:
    now = await snapshot(repo, *roots)
    changed = {
        name: {"before": before.tables.get(name, []), "now": now.tables.get(name, [])}
        for name in {*before.tables, *now.tables}
        if before.tables.get(name, []) != now.tables.get(name, [])
    }
    assert not changed, f"撤销后这些表没放回原样: {changed}"
    assert now.files == before.files, "撤销后文件没放回原样"
