"""社区记载库 (``community-cast.db``, 第一层原始数据): 独立 SQLite, 不经 Alembic.

每部作品每个来源一行当前记录 (状态、来源网址、取得时间、站内出演者原样); 内容 (状态或出演者) 变了时旧记录整行追加进
``film_cast_history``, 不覆盖丢掉; 内容没变只更新取得时间. 只存来源给出的东西, 与演员库的对照在读取时现算.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from ..crawlers.sites.fc2cmadb import CastState, CommunityActress

STORE_FILENAME = "community-cast.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS film_cast (
        number TEXT NOT NULL, site TEXT NOT NULL, state TEXT NOT NULL, source_url TEXT NOT NULL,
        entries TEXT NOT NULL, first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (number, site))""",
    """CREATE TABLE IF NOT EXISTS film_cast_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL, site TEXT NOT NULL, state TEXT NOT NULL,
        source_url TEXT NOT NULL, entries TEXT NOT NULL, first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL,
        replaced_at TEXT NOT NULL)""",
)

STORED_STATES = frozenset({CastState.FOUND, CastState.NOT_FOUND, CastState.NO_CAST_FIELD})
"""站点对这部作品给出的结论才入库; 没登录 / 登录过期是本机的状态, 不覆盖已有记录."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _dump(actresses: tuple[CommunityActress, ...]) -> str:
    rows = [{"id": a.actress_id, "name": a.name, "aliases": list(a.aliases), "url": a.url} for a in actresses]
    return json.dumps(rows, ensure_ascii=False, sort_keys=True)


def _load(text: str) -> tuple[CommunityActress, ...]:
    rows = json.loads(text)
    return tuple(
        CommunityActress(actress_id=int(r["id"]), name=str(r["name"]), aliases=tuple(r["aliases"]), url=str(r["url"]))
        for r in rows
    )


@dataclass(frozen=True)
class FilmCastRecord:
    number: str
    site: str
    state: CastState
    source_url: str
    actresses: tuple[CommunityActress, ...]
    first_seen_at: str
    fetched_at: str


class CommunityCastStore:
    def __init__(self, path: Path) -> None:
        self._path = path

    @asynccontextmanager
    async def _connect(self) -> AsyncGenerator[aiosqlite.Connection]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self._path) as conn:
            for statement in _SCHEMA:
                await conn.execute(statement)
            yield conn

    async def get(self, number: str, site: str) -> FilmCastRecord | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT number, site, state, source_url, entries, first_seen_at, fetched_at FROM film_cast"
                " WHERE number = ? AND site = ?",
                (number, site),
            )
            row = await cursor.fetchone()
        return _record(row) if row is not None else None

    async def all_found(self, site: str) -> list[FilmCastRecord]:
        """有出演者的当前记录 (演员页反查用; 记录量是库里 FC2 片的量级)."""
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT number, site, state, source_url, entries, first_seen_at, fetched_at FROM film_cast"
                " WHERE site = ? AND state = ? AND entries != '[]' ORDER BY number",
                (site, CastState.FOUND.value),
            )
            rows = await cursor.fetchall()
        return [_record(row) for row in rows]

    async def save(
        self, number: str, site: str, state: CastState, source_url: str, actresses: tuple[CommunityActress, ...]
    ) -> FilmCastRecord:
        if state not in STORED_STATES:
            raise ValueError(f"state {state} is not stored")
        now = now_iso()
        entries = _dump(actresses)
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT state, source_url, entries, first_seen_at, fetched_at FROM film_cast WHERE number = ? AND site = ?",
                (number, site),
            )
            old = await cursor.fetchone()
            first_seen = now
            if old is not None:
                old_state, old_url, old_entries, old_first, old_fetched = old
                first_seen = old_first
                if (old_state, old_entries) != (state.value, entries):
                    await conn.execute(
                        "INSERT INTO film_cast_history (number, site, state, source_url, entries, first_seen_at,"
                        " fetched_at, replaced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (number, site, old_state, old_url, old_entries, old_first, old_fetched, now),
                    )
                    first_seen = now
            await conn.execute(
                "INSERT INTO film_cast (number, site, state, source_url, entries, first_seen_at, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (number, site) DO UPDATE SET state = excluded.state,"
                " source_url = excluded.source_url, entries = excluded.entries,"
                " first_seen_at = excluded.first_seen_at, fetched_at = excluded.fetched_at",
                (number, site, state.value, source_url, entries, first_seen, now),
            )
            await conn.commit()
        return FilmCastRecord(number, site, state, source_url, actresses, first_seen, now)

    async def history(self, number: str, site: str) -> list[FilmCastRecord]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT number, site, state, source_url, entries, first_seen_at, fetched_at FROM film_cast_history"
                " WHERE number = ? AND site = ? ORDER BY id",
                (number, site),
            )
            rows = await cursor.fetchall()
        return [_record(row) for row in rows]


def _record(row: tuple[str, str, str, str, str, str, str] | aiosqlite.Row) -> FilmCastRecord:
    number, site, state, source_url, entries, first_seen, fetched = tuple(row)
    return FilmCastRecord(
        number=number,
        site=site,
        state=CastState(state),
        source_url=source_url,
        actresses=_load(entries),
        first_seen_at=first_seen,
        fetched_at=fetched,
    )
