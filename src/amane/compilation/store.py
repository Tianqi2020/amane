"""avbase 作品关系的存放处 (``compilations.db``, 第一层原始数据): 独立 SQLite, 不经 Alembic.

只存来源给出的东西与取得时间, 判定结果在主库 ``movie_compilations`` / ``compilation_links``, 随时可由这里与片库重算.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from .avbase import AvbaseWork, WorkRef

__all__ = ["COMPILATION_DB_NAME", "CompilationStore", "now_iso"]

COMPILATION_DB_NAME = "compilations.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS avbase_works (
        key TEXT NOT NULL, prefix TEXT NOT NULL, number TEXT NOT NULL, title TEXT NOT NULL, release TEXT,
        actors TEXT NOT NULL, children TEXT NOT NULL, parents TEXT NOT NULL, fetched_at TEXT NOT NULL,
        PRIMARY KEY (key, prefix)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS lookups (
        term TEXT PRIMARY KEY, looked_at TEXT NOT NULL) WITHOUT ROWID""",
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID",
)
_COLUMNS = "number, prefix, title, release, actors, children, parents, fetched_at"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class CompilationStore:
    """会话级单连接, 首次用到才建文件."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None

    async def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self._path)
            await conn.execute("PRAGMA journal_mode=WAL")
            for statement in _SCHEMA:
                await conn.execute(statement)
            await conn.commit()
            self._conn = conn
        return self._conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def put_works(self, works: Iterable[AvbaseWork]) -> None:
        """写入作品; 已有更新的一份时不动 (离线读存档不能盖掉之后查到的)."""
        db = await self._db()
        await db.executemany(
            f"INSERT INTO avbase_works (key, {_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (key, prefix) DO UPDATE SET number=excluded.number, title=excluded.title,"
            " release=excluded.release, actors=excluded.actors, children=excluded.children, parents=excluded.parents,"
            " fetched_at=excluded.fetched_at WHERE excluded.fetched_at >= avbase_works.fetched_at",
            [
                (
                    work.key,
                    work.number,
                    work.prefix,
                    work.title,
                    work.release,
                    json.dumps(work.actors, ensure_ascii=False),
                    _dump_refs(work.children),
                    _dump_refs(work.parents),
                    work.fetched_at,
                )
                for work in works
            ],
        )
        await db.commit()

    async def load_works(self) -> list[AvbaseWork]:
        db = await self._db()
        async with db.execute(f"SELECT {_COLUMNS} FROM avbase_works ORDER BY key, prefix") as cur:
            return [
                AvbaseWork(
                    number=row[0],
                    prefix=row[1],
                    title=row[2],
                    release=row[3],
                    actors=tuple(json.loads(row[4])),
                    children=_load_refs(row[5]),
                    parents=_load_refs(row[6]),
                    fetched_at=row[7],
                )
                async for row in cur
            ]

    async def work_count(self) -> int:
        db = await self._db()
        async with db.execute("SELECT count(*) FROM avbase_works") as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else 0

    async def mark_looked_up(self, terms: Sequence[str]) -> None:
        db = await self._db()
        stamp = now_iso()
        await db.executemany(
            "INSERT OR REPLACE INTO lookups (term, looked_at) VALUES (?, ?)", [(t, stamp) for t in terms]
        )
        await db.commit()

    async def lookups(self) -> dict[str, str]:
        """查过的检索词 -> 时间. 品番只在整个翻完后记, 番号查过就记 (不论有没有)."""
        db = await self._db()
        async with db.execute("SELECT term, looked_at FROM lookups") as cur:
            return {row[0]: row[1] async for row in cur}

    async def get_state(self, key: str) -> str | None:
        db = await self._db()
        async with db.execute("SELECT value FROM state WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else None

    async def set_state(self, key: str, value: str) -> None:
        db = await self._db()
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value))
        await db.commit()


def _dump_refs(refs: Sequence[WorkRef]) -> str:
    return json.dumps([[ref.number, ref.prefix, ref.title] for ref in refs], ensure_ascii=False)


def _load_refs(text: str) -> tuple[WorkRef, ...]:
    return tuple(WorkRef(number, prefix, title) for number, prefix, title in json.loads(text))
