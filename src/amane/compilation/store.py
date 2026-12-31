"""avbase 作品关系的存放处 (``compilations.db``, 第一层原始数据): 独立 SQLite, 不经 Alembic.

只存来源给出的东西与取得时间, 判定结果在主库 ``movie_compilations`` / ``compilation_links``, 随时可由这里与片库重算.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

from ..sources.safeopen import sqlite_uri
from ..store_backup import backup_if_columns_missing
from .avbase import AvbaseWork, WorkRef

__all__ = ["ARCHIVE_CURSOR", "COMPILATION_DB_NAME", "CompilationStore", "now_iso", "read_release_dates"]

COMPILATION_DB_NAME = "compilations.db"
ARCHIVE_CURSOR = "archive_cursor"
"""留存网页读到哪一行 (``state`` 的键)."""
OFFER_RETRY = timedelta(days=1)
"""DUGA 封面一时没下到的隔这么久再试."""

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS avbase_works (
        key TEXT NOT NULL, prefix TEXT NOT NULL, number TEXT NOT NULL, title TEXT NOT NULL, release TEXT,
        actors TEXT NOT NULL, children TEXT NOT NULL, parents TEXT NOT NULL, fetched_at TEXT NOT NULL, covers TEXT,
        PRIMARY KEY (key, prefix)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS lookups (
        term TEXT PRIMARY KEY, looked_at TEXT NOT NULL) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS cover_offers (
        metadata_id INTEGER PRIMARY KEY, covers TEXT NOT NULL, offered_at TEXT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID",
)
_COLUMNS = "number, prefix, title, release, actors, children, parents, fetched_at, covers"


def read_release_dates(path: Path) -> list[tuple[str, str, bool, str]]:
    """(fork) 存着的作品的 ``(番号, 发行日期, 是否只有一位出演者, 片名)``, 只读打开 (认再版查母片日期用). 同步, 放进线程里调."""
    with closing(sqlite3.connect(sqlite_uri(path, "ro"), uri=True)) as db:
        rows = db.execute("SELECT number, release, actors, title FROM avbase_works WHERE release IS NOT NULL")
        return [(number, release, len(json.loads(actors)) == 1, title) for number, release, actors, title in rows]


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
            # (fork) 下面要补列: 先备份, 做不成就不打开
            await asyncio.to_thread(backup_if_columns_missing, self._path, {"avbase_works": ("covers",)})
            conn = await aiosqlite.connect(self._path)
            await conn.execute("PRAGMA journal_mode=WAL")
            for statement in _SCHEMA:
                await conn.execute(statement)
            async with conn.execute("SELECT 1 FROM pragma_table_info('avbase_works') WHERE name='covers'") as cur:
                old = await cur.fetchone() is None
            if old:  # 早先建的库没有这一列; 加上后从头再读一遍留存的网页, 里面有当时没记的封面
                try:
                    await conn.execute("ALTER TABLE avbase_works ADD COLUMN covers TEXT")
                    await conn.execute("DELETE FROM state WHERE key=?", (ARCHIVE_CURSOR,))
                except sqlite3.OperationalError as error:  # 另一个连接刚加上
                    if "duplicate column name" not in str(error).lower():
                        raise
            await conn.commit()
            self._conn = conn
        return self._conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def put_works(self, works: Sequence[AvbaseWork]) -> None:
        """写入作品, 与已有的一份合并 (``_merge``)."""
        db = await self._db()
        await db.execute("BEGIN IMMEDIATE")  # 先读后写, 期间不让另一个连接改
        try:
            stored: dict[tuple[str, str], AvbaseWork] = {}
            for key in {work.key for work in works}:
                async with db.execute(f"SELECT {_COLUMNS} FROM avbase_works WHERE key=?", (key,)) as cur:
                    stored.update({(key, row[1]): _load_work(row) async for row in cur})
            for work in works:
                old = stored.get((work.key, work.prefix))
                stored[work.key, work.prefix] = work if old is None else _merge(old, work)
            await db.executemany(
                f"INSERT OR REPLACE INTO avbase_works (key, {_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [_dump_work(stored[at]) for at in {(work.key, work.prefix) for work in works}],
            )
        except BaseException:
            await db.rollback()
            raise
        await db.commit()

    async def load_works(self) -> list[AvbaseWork]:
        db = await self._db()
        async with db.execute(f"SELECT {_COLUMNS} FROM avbase_works ORDER BY key, prefix") as cur:
            return [_load_work(row) async for row in cur]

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

    async def cover_offers(self) -> dict[int, tuple[str, ...] | None]:
        """已经为它排过「只重做图片」的影片 -> 当时的 DUGA 封面; 一时没下到、还没到再试时间的为 ``None``."""
        db = await self._db()
        cutoff = (datetime.now(UTC) - OFFER_RETRY).isoformat(timespec="seconds")
        async with db.execute("SELECT metadata_id, covers, offered_at FROM cover_offers") as cur:
            return {
                row[0]: covers or None async for row in cur if (covers := tuple(json.loads(row[1]))) or row[2] > cutoff
            }

    async def mark_offered(self, offers: Mapping[int, Sequence[str]]) -> None:
        db = await self._db()
        stamp = now_iso()
        await db.executemany(
            "INSERT OR REPLACE INTO cover_offers (metadata_id, covers, offered_at) VALUES (?, ?, ?)",
            [(metadata_id, json.dumps(list(covers)), stamp) for metadata_id, covers in offers.items()],
        )
        await db.commit()

    async def get_state(self, key: str) -> str | None:
        db = await self._db()
        async with db.execute("SELECT value FROM state WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row is not None else None

    async def set_state(self, key: str, value: str) -> None:
        db = await self._db()
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value))
        await db.commit()


def _merge(old: AvbaseWork, new: AvbaseWork) -> AvbaseWork:
    """以晚取得的一份为准 (离线读存档不能盖掉之后查到的), 它没写的由另一份补.

    搜索页的名单只有番号, 详情页的带片名与发售日; 早先存的没记封面.
    """
    latest, other = (new, old) if new.fetched_at >= old.fetched_at else (old, new)
    return replace(
        latest,
        children=_fill(latest.children, other.children),
        parents=_fill(latest.parents, other.parents),
        covers=other.covers if latest.covers is None else latest.covers,
    )


def _fill(refs: Sequence[WorkRef], others: Sequence[WorkRef]) -> tuple[WorkRef, ...]:
    known = {(ref.prefix, ref.key): ref for ref in others}
    return tuple(
        ref
        if (other := known.get((ref.prefix, ref.key))) is None
        else replace(ref, title=ref.title or other.title, release=ref.release or other.release)
        for ref in refs
    )


def _dump_work(work: AvbaseWork) -> tuple[str | None, ...]:
    return (
        work.key,
        work.number,
        work.prefix,
        work.title,
        work.release,
        json.dumps(work.actors, ensure_ascii=False),
        _dump_refs(work.children),
        _dump_refs(work.parents),
        work.fetched_at,
        None if work.covers is None else json.dumps(work.covers),
    )


def _load_work(row: Sequence[str] | sqlite3.Row) -> AvbaseWork:
    return AvbaseWork(
        number=row[0],
        prefix=row[1],
        title=row[2],
        release=row[3],
        actors=tuple(json.loads(row[4])),
        children=_load_refs(row[5]),
        parents=_load_refs(row[6]),
        fetched_at=row[7],
        covers=None if row[8] is None else tuple(json.loads(row[8])),
    )


def _dump_refs(refs: Sequence[WorkRef]) -> str:
    return json.dumps([[ref.number, ref.prefix, ref.title, ref.release] for ref in refs], ensure_ascii=False)


def _load_refs(text: str) -> tuple[WorkRef, ...]:
    return tuple(WorkRef(*fields) for fields in json.loads(text))  # 早先存的没有发售日
