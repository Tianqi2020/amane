"""社区记载库 (``community-cast.db``, 第一层原始数据): 独立 SQLite, 不经 Alembic.

每部作品每个来源一行当前记录 (状态、来源网址、取得时间、站内出演者原样); 内容 (状态或出演者) 变了时旧记录整行追加进
``film_cast_history``, 不覆盖丢掉; 内容没变只更新取得时间. 只存来源给出的东西, 与演员库的对照在读取时现算.

站内演员的作品列表按页取: ``actress_works`` 每位演员一行 (站内主名别名、总数、末页、取过的页), ``actress_work`` 每部作品一行;
同一部作品的字段变了时旧行追加进 ``actress_work_history``. 站点删掉的关联不会从这里消失 (列表只按页覆盖到取过的作品).
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from ..crawlers.sites.fc2cmadb import ActressWork, ActressWorksPage, CastState, CommunityActress, WorksState

STORE_FILENAME = "community-cast.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS film_cast (
        number TEXT NOT NULL, site TEXT NOT NULL, state TEXT NOT NULL, source_url TEXT NOT NULL,
        entries TEXT NOT NULL, first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (number, site))""",
    """CREATE TABLE IF NOT EXISTS film_cast_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL, site TEXT NOT NULL, state TEXT NOT NULL,
        source_url TEXT NOT NULL, entries TEXT NOT NULL, first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL,
        replaced_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS actress_works (
        site TEXT NOT NULL, actress_id INTEGER NOT NULL, name TEXT NOT NULL, aliases TEXT NOT NULL, url TEXT NOT NULL,
        total INTEGER NOT NULL, last_page INTEGER NOT NULL, pages TEXT NOT NULL, fetched_at TEXT NOT NULL,
        PRIMARY KEY (site, actress_id))""",
    """CREATE TABLE IF NOT EXISTS actress_work (
        site TEXT NOT NULL, actress_id INTEGER NOT NULL, video_id INTEGER NOT NULL, title TEXT NOT NULL,
        release_date TEXT, runtime INTEGER, seller TEXT, censored INTEGER NOT NULL, removed INTEGER NOT NULL,
        first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (site, actress_id, video_id))""",
    """CREATE TABLE IF NOT EXISTS actress_work_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, actress_id INTEGER NOT NULL, video_id INTEGER NOT NULL,
        title TEXT NOT NULL, release_date TEXT, runtime INTEGER, seller TEXT, censored INTEGER NOT NULL,
        removed INTEGER NOT NULL, first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL, replaced_at TEXT NOT NULL)""",
)
_WORK_COLUMNS = "video_id, title, release_date, runtime, seller, censored, removed, first_seen_at, fetched_at"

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


@dataclass(frozen=True)
class StoredWork:
    work: ActressWork
    first_seen_at: str
    fetched_at: str


@dataclass(frozen=True)
class ActressWorksRecord:
    site: str
    actress: CommunityActress
    total: int
    last_page: int
    pages: tuple[int, ...]
    """取过的页号 (升序)."""
    fetched_at: str
    works: tuple[StoredWork, ...]
    """按发售日从新到旧 (没有日期的排最后), 同日按商品号从大到小."""


def _work_row(work: ActressWork) -> tuple[str, str | None, int | None, str | None, int, int]:
    return (work.title, work.release_date, work.runtime, work.seller, int(work.censored), int(work.removed))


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

    async def recorded_numbers(self, site: str) -> set[str]:
        """有当前记录 (任何结论) 的作品."""
        async with self._connect() as conn:
            cursor = await conn.execute("SELECT number FROM film_cast WHERE site = ?", (site,))
            rows = await cursor.fetchall()
        return {str(row[0]) for row in rows}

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

    async def save_works(self, site: str, page: ActressWorksPage) -> ActressWorksRecord:
        """存一页作品列表 (只收 ``WorksState.FOUND`` 且带演员的页); 返回存后的整份记录."""
        if page.state is not WorksState.FOUND or page.actress is None:
            raise ValueError(f"page state {page.state} is not stored")
        actress, now = page.actress, now_iso()
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT pages FROM actress_works WHERE site = ? AND actress_id = ?", (site, actress.actress_id)
            )
            old = await cursor.fetchone()
            pages = sorted({*(json.loads(old[0]) if old is not None else []), page.page})
            await conn.execute(
                "INSERT INTO actress_works (site, actress_id, name, aliases, url, total, last_page, pages, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (site, actress_id) DO UPDATE SET name = excluded.name,"
                " aliases = excluded.aliases, url = excluded.url, total = excluded.total,"
                " last_page = excluded.last_page, pages = excluded.pages, fetched_at = excluded.fetched_at",
                (
                    site,
                    actress.actress_id,
                    actress.name,
                    json.dumps(list(actress.aliases), ensure_ascii=False),
                    actress.url,
                    page.total,
                    page.last_page,
                    json.dumps(pages),
                    now,
                ),
            )
            for work in page.works:
                await self._upsert_work(conn, site, actress.actress_id, work, now)
            await conn.commit()
        record = await self.works(site, actress.actress_id)
        if record is None:  # 同一连接刚写入并提交, 只有库文件被外部删掉才会走到这里
            raise RuntimeError(f"actress {actress.actress_id} works vanished right after saving")
        return record

    @staticmethod
    async def _upsert_work(conn: aiosqlite.Connection, site: str, actress_id: int, work: ActressWork, now: str) -> None:
        cursor = await conn.execute(
            "SELECT title, release_date, runtime, seller, censored, removed, first_seen_at, fetched_at FROM actress_work"
            " WHERE site = ? AND actress_id = ? AND video_id = ?",
            (site, actress_id, work.video_id),
        )
        old = await cursor.fetchone()
        first_seen = now
        if old is not None:
            first_seen = old[6]
            if tuple(old[:6]) != _work_row(work):
                await conn.execute(
                    f"INSERT INTO actress_work_history (site, actress_id, {_WORK_COLUMNS}, replaced_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (site, actress_id, work.video_id, *old, now),
                )
                first_seen = now
        await conn.execute(
            f"INSERT INTO actress_work (site, actress_id, {_WORK_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (site, actress_id, video_id) DO UPDATE SET title = excluded.title,"
            " release_date = excluded.release_date, runtime = excluded.runtime, seller = excluded.seller,"
            " censored = excluded.censored, removed = excluded.removed, first_seen_at = excluded.first_seen_at,"
            " fetched_at = excluded.fetched_at",
            (site, actress_id, work.video_id, *_work_row(work), first_seen, now),
        )

    async def works(self, site: str, actress_id: int) -> ActressWorksRecord | None:
        async with self._connect() as conn:
            cursor = await conn.execute(
                "SELECT actress_id, name, aliases, url, total, last_page, pages, fetched_at FROM actress_works"
                " WHERE site = ? AND actress_id = ?",
                (site, actress_id),
            )
            head = await cursor.fetchone()
            if head is None:
                return None
            cursor = await conn.execute(
                f"SELECT {_WORK_COLUMNS} FROM actress_work WHERE site = ? AND actress_id = ?"
                " ORDER BY release_date IS NULL, release_date DESC, video_id DESC",
                (site, actress_id),
            )
            rows = await cursor.fetchall()
        aid, name, aliases, url, total, last_page, pages, fetched = tuple(head)
        return ActressWorksRecord(
            site=site,
            actress=CommunityActress(actress_id=int(aid), name=name, aliases=tuple(json.loads(aliases)), url=url),
            total=int(total),
            last_page=int(last_page),
            pages=tuple(json.loads(pages)),
            fetched_at=fetched,
            works=tuple(_stored_work(row) for row in rows),
        )

    async def work_history(self, site: str, actress_id: int, video_id: int) -> list[StoredWork]:
        async with self._connect() as conn:
            cursor = await conn.execute(
                f"SELECT {_WORK_COLUMNS} FROM actress_work_history WHERE site = ? AND actress_id = ? AND video_id = ?"
                " ORDER BY id",
                (site, actress_id, video_id),
            )
            rows = await cursor.fetchall()
        return [_stored_work(row) for row in rows]


def _stored_work(row: tuple[object, ...] | aiosqlite.Row) -> StoredWork:
    video_id, title, release, runtime, seller, censored, removed, first_seen, fetched = tuple(row)
    work = ActressWork(
        video_id=int(str(video_id)),
        title=str(title),
        release_date=str(release) if release is not None else None,
        runtime=int(str(runtime)) if runtime is not None else None,
        seller=str(seller) if seller is not None else None,
        censored=bool(censored),
        removed=bool(removed),
    )
    return StoredWork(work=work, first_seen_at=str(first_seen), fetched_at=str(fetched))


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
