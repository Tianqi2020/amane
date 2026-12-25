"""声纹的存放处 (``sound_prints.db``): 独立 SQLite, 不经 Alembic. 删掉这个文件只需要重新取声纹, 不丢别的数据.

影片按番号的比对键 (``numbers.number_key``) 记, 与片库里的条目 id 无关: 影片删除后重新入库, 取过的声纹仍然可用.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from time import time_ns

import aiosqlite

from ..models import SoundResult
from ..store import now_iso
from .match import Heard
from .prints import VERSION, SoundPrint, joined

__all__ = ["SOUND_DB_NAME", "Failure", "SoundStore", "Usage"]

SOUND_DB_NAME = "sound_prints.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS prints (
        film TEXT NOT NULL, part INTEGER NOT NULL, version INTEGER NOT NULL, seconds REAL NOT NULL,
        taken_at TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY (film, part))""",
    """CREATE TABLE IF NOT EXISTS failures (
        film TEXT NOT NULL, part INTEGER NOT NULL, reason TEXT NOT NULL, tried_at TEXT NOT NULL,
        PRIMARY KEY (film, part)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS pairs (
        compilation TEXT NOT NULL, source TEXT NOT NULL, version INTEGER NOT NULL, matched INTEGER NOT NULL,
        spans TEXT NOT NULL, compared_at TEXT NOT NULL, PRIMARY KEY (compilation, source)) WITHOUT ROWID""",
    "CREATE TABLE IF NOT EXISTS requests (film TEXT PRIMARY KEY, asked_at TEXT NOT NULL) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID",
)
_UNJUDGED = "unjudged"


@dataclass(frozen=True, slots=True)
class Failure:
    reason: str
    tried_at: str


@dataclass(frozen=True, slots=True)
class Usage:
    films: int
    size: int


class SoundStore:
    """单连接, 首次用到才建文件."""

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

    # --- 声纹 ---

    async def put_print(self, film: str, part: int, taken: SoundPrint) -> None:
        """换掉旧的, 用旧的比过的结果作废."""
        db = await self._db()
        await db.execute(
            "INSERT OR REPLACE INTO prints (film, part, version, seconds, taken_at, data) VALUES (?,?,?,?,?,?)",
            (film, part, VERSION, taken.seconds, now_iso(), taken.dump()),
        )
        await db.execute("DELETE FROM pairs WHERE compilation=? OR source=?", (film, film))
        await db.execute("DELETE FROM failures WHERE film=? AND part=?", (film, part))
        await db.commit()

    async def lengths(self) -> dict[str, dict[int, float]]:
        """取过声纹的影片: 番号 -> 第几个文件 -> 秒数."""
        db = await self._db()
        found: dict[str, dict[int, float]] = {}
        async with db.execute("SELECT film, part, seconds FROM prints WHERE version=?", (VERSION,)) as cur:
            async for film, part, seconds in cur:
                found.setdefault(film, {})[part] = seconds
        return found

    async def load(self, film: str) -> SoundPrint | None:
        db = await self._db()
        query = "SELECT data FROM prints WHERE film=? AND version=? ORDER BY part"
        async with db.execute(query, (film, VERSION)) as cur:
            parts = [SoundPrint.load(row[0]) async for row in cur]
        return joined(parts) if parts else None

    async def fail(self, film: str, part: int, reason: str) -> None:
        db = await self._db()
        await db.execute(
            "INSERT OR REPLACE INTO failures (film, part, reason, tried_at) VALUES (?,?,?,?)",
            (film, part, reason, now_iso()),
        )
        await db.commit()

    async def failures(self) -> dict[tuple[str, int], Failure]:
        db = await self._db()
        async with db.execute("SELECT film, part, reason, tried_at FROM failures") as cur:
            return {(row[0], row[1]): Failure(row[2], row[3]) async for row in cur}

    async def usage(self) -> Usage:
        db = await self._db()
        async with db.execute("SELECT count(DISTINCT film), coalesce(sum(length(data)), 0) FROM prints") as cur:
            row = await cur.fetchone()
        return Usage(row[0], row[1]) if row is not None else Usage(0, 0)

    # --- 比过的 ---

    async def put_pair(self, compilation: str, source: str, heard: Heard) -> None:
        """记下结果, 并记着要重算一次合集."""
        db = await self._db()
        await db.execute(
            "INSERT OR REPLACE INTO pairs (compilation, source, version, matched, spans, compared_at)"
            " VALUES (?,?,?,?,?,?)",
            (compilation, source, VERSION, heard.matched, json.dumps(heard.spans), now_iso()),
        )
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (_UNJUDGED, str(time_ns())))
        await db.commit()

    async def results(self) -> list[SoundResult]:
        db = await self._db()
        query = "SELECT compilation, source, spans, matched FROM pairs WHERE version=? ORDER BY compilation, source"
        async with db.execute(query, (VERSION,)) as cur:
            return [
                SoundResult(row[0], row[1], tuple((a, b, c) for a, b, c in json.loads(row[2])), bool(row[3]))
                async for row in cur
            ]

    async def unjudged(self) -> str | None:
        """有新结果还没算进合集时返回它的记号, 每次有新结果都会变."""
        db = await self._db()
        async with db.execute("SELECT value FROM state WHERE key=?", (_UNJUDGED,)) as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else None

    async def judged(self, mark: str) -> None:
        """``mark`` 为止的结果都算进合集了; 之后又有新结果时不清除."""
        db = await self._db()
        await db.execute("DELETE FROM state WHERE key=? AND value=?", (_UNJUDGED, mark))
        await db.commit()

    # --- 用户要求重新核对的合集 ---

    async def ask(self, film: str, sources: Iterable[str]) -> None:
        """重新比, 没取到声音的也再试一次. 取过的声纹留着用."""
        db = await self._db()
        await db.execute("DELETE FROM pairs WHERE compilation=?", (film,))
        await db.executemany("DELETE FROM failures WHERE film=?", [(name,) for name in (film, *sources)])
        await db.execute("INSERT OR REPLACE INTO requests (film, asked_at) VALUES (?,?)", (film, now_iso()))
        await db.commit()

    async def asked(self) -> list[str]:
        db = await self._db()
        async with db.execute("SELECT film FROM requests ORDER BY asked_at, film") as cur:
            return [row[0] async for row in cur]

    async def answered(self, film: str) -> None:
        db = await self._db()
        await db.execute("DELETE FROM requests WHERE film=?", (film,))
        await db.commit()
