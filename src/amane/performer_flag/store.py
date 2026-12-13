"""名单来源库 (``performer-lists.db``, 第一层原始数据): 独立 SQLite, 不经 Alembic, 数据管理页归「受保护」.

只存来源给出的东西与取得时间: 演员条目 (名字、别名、来源地址、类别原文依据、原文字段)、作品记录 (番号比对键、出处地址),
同步运行记录与游标. 来源不再给出的作品只标 ``removed_at``, 不删行; 判定读 ``removed_at IS NULL`` 的行.
判定结果 (第二层) 在主库 ``movie_performer_flags`` / ``actor_performer_flags``, 随时可由本库重算.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from .kinds import CategoryBasis, ListSource, PerformerCategory, SourceActor, SourceWork

LIST_DB_NAME = "performer-lists.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS list_actors (
        source TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, names TEXT NOT NULL, url TEXT NOT NULL,
        categories TEXT NOT NULL, bases TEXT NOT NULL, profile TEXT NOT NULL, payload_sha TEXT NOT NULL,
        first_seen_at TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (source, key))""",
    """CREATE TABLE IF NOT EXISTS list_works (
        source TEXT NOT NULL, actor_key TEXT NOT NULL, ref TEXT NOT NULL, number_key TEXT NOT NULL, label TEXT NOT NULL,
        url TEXT NOT NULL, cats TEXT NOT NULL, words TEXT NOT NULL, cast_size INTEGER,
        first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, removed_at TEXT,
        PRIMARY KEY (source, actor_key, ref, number_key))""",
    "CREATE INDEX IF NOT EXISTS ix_list_works_number ON list_works(number_key) WHERE removed_at IS NULL",
    """CREATE TABLE IF NOT EXISTS list_pages (
        source TEXT NOT NULL, page TEXT NOT NULL, display TEXT NOT NULL, status TEXT NOT NULL,
        listed_at TEXT NOT NULL, fetched_at TEXT, PRIMARY KEY (source, page))""",
    "CREATE TABLE IF NOT EXISTS list_state (source TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (source, key))",
    """CREATE TABLE IF NOT EXISTS list_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, mode TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, status TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '{}',
        task_id INTEGER)""",
)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _actor_sha(actor: SourceActor) -> str:
    payload = _dump(
        [actor.name, list(actor.names), actor.url, [c.value for c in actor.categories], actor.profile]
        + [[b.source, b.text, b.category.value] for b in actor.bases]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class StoredActor:
    actor: SourceActor
    fetched_at: str


@dataclass(frozen=True)
class RunRecord:
    id: int
    source: str
    mode: str
    started_at: str
    finished_at: str | None
    status: str
    requests: int
    detail: dict[str, Any]


class ListStore:
    """会话级单连接, 惰性建连; 方法互不嵌套."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None

    async def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self._path)
            conn.row_factory = aiosqlite.Row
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

    # --- 演员与作品 ---

    async def upsert_actors(self, actors: Iterable[SourceActor], *, fetched_at: str | None = None) -> int:
        """写入 / 更新演员条目; 返回新增或内容有变的条数."""
        db = await self._db()
        stamp = fetched_at or now_iso()
        changed = 0
        for actor in actors:
            sha = _actor_sha(actor)
            row = await (
                await db.execute(
                    "SELECT payload_sha FROM list_actors WHERE source=? AND key=?", (actor.source, actor.key)
                )
            ).fetchone()
            if row is not None and row["payload_sha"] == sha:
                await db.execute(
                    "UPDATE list_actors SET fetched_at=? WHERE source=? AND key=?", (stamp, actor.source, actor.key)
                )
                continue
            changed += 1
            await db.execute(
                "INSERT INTO list_actors (source,key,name,names,url,categories,bases,profile,payload_sha,first_seen_at,fetched_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source,key) DO UPDATE SET name=excluded.name,"
                " names=excluded.names, url=excluded.url, categories=excluded.categories, bases=excluded.bases,"
                " profile=excluded.profile, payload_sha=excluded.payload_sha, fetched_at=excluded.fetched_at",
                (
                    actor.source,
                    actor.key,
                    actor.name,
                    _dump(list(actor.names)),
                    actor.url,
                    _dump([c.value for c in actor.categories]),
                    _dump([[b.source, b.text, b.category.value] for b in actor.bases]),
                    _dump(actor.profile),
                    sha,
                    stamp,
                    stamp,
                ),
            )
        await db.commit()
        return changed

    async def replace_works(
        self,
        source: ListSource,
        works: Sequence[SourceWork],
        *,
        scope_refs: Iterable[str] | None = None,
        scope_actors: Iterable[str] | None = None,
    ) -> tuple[int, int]:
        """写入作品记录; ``scope_refs`` (按文章) 或 ``scope_actors`` (按演员页) 圈定本批覆盖的范围, 范围内这次没再给出的行标 ``removed_at``.
        返回 (新增行数, 标记移除行数)."""
        db = await self._db()
        stamp = now_iso()
        added = 0
        keep: set[tuple[str, str, str, str]] = set()
        for work in works:
            ident = (work.source, work.actor_key, work.ref, work.number_key)
            keep.add(ident)
            existing = await (
                await db.execute(
                    "SELECT 1 FROM list_works WHERE source=? AND actor_key=? AND ref=? AND number_key=?", ident
                )
            ).fetchone()
            values = (
                work.label,
                work.url,
                _dump([c.value for c in work.cats]),
                _dump([c.value for c in work.words]),
                work.cast_size,
            )
            if existing is None:
                added += 1
                await db.execute(
                    "INSERT INTO list_works (source,actor_key,ref,number_key,label,url,cats,words,cast_size,first_seen_at,last_seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (*ident, *values, stamp, stamp),
                )
            else:
                await db.execute(
                    "UPDATE list_works SET label=?, url=?, cats=?, words=?, cast_size=?, last_seen_at=?, removed_at=NULL"
                    " WHERE source=? AND actor_key=? AND ref=? AND number_key=?",
                    (*values, stamp, *ident),
                )
        removed = 0
        scopes: list[tuple[str, str]] = [("ref", r) for r in scope_refs or ()] + [
            ("actor_key", a) for a in scope_actors or ()
        ]
        for column, scope in scopes:
            rows = await (
                await db.execute(
                    f"SELECT actor_key, ref, number_key FROM list_works WHERE source=? AND {column}=? AND removed_at IS NULL",
                    (source, scope),
                )
            ).fetchall()
            for row in rows:
                if (source.value, row["actor_key"], row["ref"], row["number_key"]) in keep:
                    continue
                removed += 1
                await db.execute(
                    "UPDATE list_works SET removed_at=? WHERE source=? AND actor_key=? AND ref=? AND number_key=?",
                    (stamp, source, row["actor_key"], row["ref"], row["number_key"]),
                )
        await db.commit()
        return added, removed

    async def load_actors(self) -> list[SourceActor]:
        db = await self._db()
        rows = await (await db.execute("SELECT * FROM list_actors ORDER BY source, key")).fetchall()
        return [
            SourceActor(
                source=ListSource(row["source"]),
                key=row["key"],
                name=row["name"],
                names=tuple(json.loads(row["names"])),
                url=row["url"],
                categories=tuple(PerformerCategory(c) for c in json.loads(row["categories"])),
                bases=tuple(CategoryBasis(s, t, PerformerCategory(c)) for s, t, c in json.loads(row["bases"])),
                profile=json.loads(row["profile"]),
            )
            for row in rows
        ]

    async def load_works(self) -> list[SourceWork]:
        db = await self._db()
        rows = await (await db.execute("SELECT * FROM list_works WHERE removed_at IS NULL")).fetchall()
        return [
            SourceWork(
                source=ListSource(row["source"]),
                actor_key=row["actor_key"],
                ref=row["ref"],
                number_key=row["number_key"],
                label=row["label"],
                url=row["url"],
                cats=tuple(PerformerCategory(c) for c in json.loads(row["cats"])),
                words=tuple(PerformerCategory(c) for c in json.loads(row["words"])),
                cast_size=row["cast_size"],
            )
            for row in rows
        ]

    # --- NHpedia 演员页队列 ---

    async def list_pages(self, source: ListSource, entries: Iterable[tuple[str, str]]) -> int:
        """登记首页索引里的页面 (已有的不动); 返回新登记数."""
        db = await self._db()
        stamp = now_iso()
        new = 0
        for page, display in entries:
            cur = await db.execute(
                "INSERT OR IGNORE INTO list_pages (source,page,display,status,listed_at) VALUES (?,?,?,'new',?)",
                (source, page, display, stamp),
            )
            new += cur.rowcount
        await db.commit()
        return new

    async def pages_to_fetch(self, source: ListSource, limit: int, *, stale_before: str) -> list[str]:
        """还没取过的页面优先, 然后是取得时间早于 ``stale_before`` 的 (最旧的先); 不是演员页的 (``non_actor``) 取得后很久才重查."""
        db = await self._db()
        rows = await (
            await db.execute(
                "SELECT page FROM list_pages WHERE source=? AND (fetched_at IS NULL OR fetched_at < ?)"
                " ORDER BY fetched_at IS NOT NULL, fetched_at, listed_at, page LIMIT ?",
                (source, stale_before, limit),
            )
        ).fetchall()
        return [row["page"] for row in rows]

    async def mark_page(self, source: ListSource, page: str, status: str) -> None:
        db = await self._db()
        await db.execute(
            "UPDATE list_pages SET status=?, fetched_at=? WHERE source=? AND page=?", (status, now_iso(), source, page)
        )
        await db.commit()

    async def page_counts(self, source: ListSource) -> dict[str, int]:
        db = await self._db()
        rows = await (
            await db.execute("SELECT status, COUNT(*) n FROM list_pages WHERE source=? GROUP BY status", (source,))
        ).fetchall()
        return {row["status"]: row["n"] for row in rows}

    # --- 游标与运行记录 ---

    async def get_state(self, source: ListSource, key: str) -> str | None:
        db = await self._db()
        row = await (
            await db.execute("SELECT value FROM list_state WHERE source=? AND key=?", (source, key))
        ).fetchone()
        return None if row is None else str(row["value"])

    async def set_state(self, source: ListSource, key: str, value: str) -> None:
        db = await self._db()
        await db.execute(
            "INSERT INTO list_state (source,key,value) VALUES (?,?,?) ON CONFLICT(source,key) DO UPDATE SET value=excluded.value",
            (source, key, value),
        )
        await db.commit()

    async def start_run(self, source: ListSource, mode: str, task_id: int | None) -> int:
        db = await self._db()
        cur = await db.execute(
            "INSERT INTO list_runs (source,mode,started_at,status,task_id) VALUES (?,?,?,'running',?)",
            (source, mode, now_iso(), task_id),
        )
        await db.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    async def finish_run(self, run_id: int, status: str, requests: int, detail: dict[str, Any]) -> None:
        db = await self._db()
        await db.execute(
            "UPDATE list_runs SET finished_at=?, status=?, requests=?, detail=? WHERE id=?",
            (now_iso(), status, requests, _dump(detail), run_id),
        )
        await db.commit()

    async def last_runs(self, source: ListSource, limit: int = 5) -> list[RunRecord]:
        db = await self._db()
        rows = await (
            await db.execute("SELECT * FROM list_runs WHERE source=? ORDER BY id DESC LIMIT ?", (source, limit))
        ).fetchall()
        return [
            RunRecord(
                r["id"],
                r["source"],
                r["mode"],
                r["started_at"],
                r["finished_at"],
                r["status"],
                r["requests"],
                json.loads(r["detail"]),
            )
            for r in rows
        ]

    async def last_success_at(self, source: ListSource) -> str | None:
        db = await self._db()
        row = await (
            await db.execute(
                "SELECT finished_at FROM list_runs WHERE source=? AND status IN ('done','partial') ORDER BY id DESC LIMIT 1",
                (source,),
            )
        ).fetchone()
        return None if row is None else row["finished_at"]

    async def counts(self, source: ListSource) -> tuple[int, int]:
        db = await self._db()
        actors = await (await db.execute("SELECT COUNT(*) n FROM list_actors WHERE source=?", (source,))).fetchone()
        works = await (
            await db.execute("SELECT COUNT(*) n FROM list_works WHERE source=? AND removed_at IS NULL", (source,))
        ).fetchone()
        return int(actors["n"]) if actors else 0, int(works["n"]) if works else 0
