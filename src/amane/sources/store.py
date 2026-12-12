"""第一层来源库 (站点观测): 独立 SQLite (``sources.db``), 只追加, 不经 Alembic, 数据管理页归「受保护」.

只记「站点给了什么」, 不记项目怎么处理 (后者在第二层 ``lineage.db``, 用 ``payload_sha256 + site_key`` 引用这里).
表都用 ``lineage.append_only`` 建 (公共列: ``id`` / ``created_at`` / ``superseded_at`` / ``superseded_by`` / ``code_version`` /
``source`` / ``decided_by`` / ``note``):

- ``snapshots``: 站点快照观测. 逻辑键 ``(subject_kind, subject_key, site_key)``, 同键新内容追加并取代旧行; ``payload`` 是 zstd 压缩的规范 JSON
  (去掉顶层 ``_`` 标记键, 与 ``payload_sha256`` 同口径).
- ``snapshot_seen``: 内容没变 (同键哈希与当前行相同) 时只追加一行「某时刻站点仍是这个值」.
- ``page_fetches``: 详情阶段截到的每个页面应答 (网址、状态码、类型...); 原文按 ``page_sha256`` 放在 ``raw-pages.db``.
- ``fetch_attempts``: 真请求没产出可用快照 (没找到 / 空结果 / 与线索对不上 / 出错): 只记尝试, **不顶替**已有快照.

写入顺序: 第一层 -> 第二层 -> 主库. ``record_observations`` 一部片的全部观测在一个事务里写完; 写失败只记 error, 不抛 (不挡刮削).
表结构版本用 ``PRAGMA user_version`` 自管; 会话级单连接, 首次用到才建文件.
本期不含 resource_fetches / purge_log / purged_snapshots.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from compression import zstd
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiosqlite
import structlog

from ..db import raw_archive
from ..lineage import append_only as ao

if TYPE_CHECKING:
    from pathlib import Path

    from ..aggregate.models import FetchAttempt, SiteObservation
    from ..crawlers.http import CapturedPage
    from .pages import RawPageStore

logger = structlog.get_logger()

SOURCES_DB_NAME = "sources.db"
SCHEMA_VERSION = 1

_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_SOURCES_FILES = frozenset(SOURCES_DB_NAME + suffix for suffix in _SQLITE_SUFFIXES)

SNAPSHOTS = "snapshots"
SNAPSHOT_SEEN = "snapshot_seen"
PAGE_FETCHES = "page_fetches"
FETCH_ATTEMPTS = "fetch_attempts"

TIME_BASIS_OBSERVED = "observed"

_SNAPSHOT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload BLOB NOT NULL, detail_url TEXT, "
    "fetched_at TEXT NOT NULL, time_basis TEXT NOT NULL DEFAULT 'observed', task_id INTEGER, page_shas TEXT, "
    "duration_ms INTEGER, http_status INTEGER"
)
_SEEN_COLUMNS = "snapshot_id INTEGER NOT NULL, seen_at TEXT NOT NULL, task_id INTEGER, page_shas TEXT"
_PAGE_COLUMNS = (
    "snapshot_id INTEGER, seen_id INTEGER, attempt_id INTEGER, method TEXT, url TEXT, final_url TEXT, "
    "http_status INTEGER, content_type TEXT, fetched_at TEXT NOT NULL, rendered INTEGER NOT NULL DEFAULT 0, "
    "truncated INTEGER NOT NULL DEFAULT 0, page_sha256 TEXT"
)
_ATTEMPT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, http_status INTEGER, fetched_at TEXT NOT NULL, "
    "task_id INTEGER, page_shas TEXT, duration_ms INTEGER"
)


def is_sources_file(name: str) -> bool:
    """文件名是否属于来源库 (含 WAL / SHM / journal 旁路文件)."""
    return name.lower() in _SOURCES_FILES


def is_empty_snapshot(payload: Mapping[str, Any]) -> bool:
    """除番号外没有任何字段 (全是空值): 站点其实没给东西, 不当快照."""
    return not any(value for key, value in payload.items() if key != "number" and not str(key).startswith("_"))


def _iso(moment: datetime) -> str:
    return (
        moment.astimezone(UTC).isoformat(timespec="seconds") if moment.tzinfo else moment.isoformat(timespec="seconds")
    )


def _encode_payload(payload: Mapping[str, Any]) -> tuple[str, bytes]:
    stripped = raw_archive.strip_marks(payload)
    return raw_archive.payload_sha256(stripped), zstd.compress(raw_archive.canonical_bytes(stripped))


def decode_payload(blob: bytes) -> dict[str, Any]:
    """还原 ``snapshots.payload`` (zstd 压缩的规范 JSON)."""
    return json.loads(zstd.decompress(bytes(blob)).decode("utf-8"))


def _json_list(values: Sequence[str]) -> str | None:
    return json.dumps(list(values)) if values else None


def _last_status(pages: Sequence[CapturedPage]) -> int | None:
    return next((p.http_status for p in reversed(pages) if p.http_status is not None), None)


class SourcesStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str, pages: RawPageStore | None = None) -> None:
        self._db_path = str(db_path)
        self._pages = pages
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def path(self) -> str:
        return self._db_path

    async def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    conn = await aiosqlite.connect(self._db_path)
                    try:
                        await conn.execute("PRAGMA journal_mode=WAL")
                        async with conn.execute("PRAGMA user_version") as cur:
                            row = await cur.fetchone()
                        version = int(row[0]) if row else 0
                        if version > SCHEMA_VERSION:
                            raise RuntimeError(f"{SOURCES_DB_NAME} 的表结构版本 {version} 比本程序认识的新")
                        await self._create_tables(conn)
                        if version < SCHEMA_VERSION:
                            await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                            await conn.commit()
                    except BaseException:
                        await conn.close()
                        raise
                    self._conn = conn
        return self._conn

    @staticmethod
    async def _create_tables(conn: aiosqlite.Connection) -> None:
        await ao.ensure_table(
            conn,
            SNAPSHOTS,
            _SNAPSHOT_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_key ON {SNAPSHOTS}(subject_kind, subject_key, site_key)",
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_payload ON {SNAPSHOTS}(payload_sha256)",
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_metadata ON {SNAPSHOTS}(metadata_id)",
            ),
        )
        await ao.ensure_table(
            conn,
            SNAPSHOT_SEEN,
            _SEEN_COLUMNS,
            indexes=(f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOT_SEEN}_snapshot ON {SNAPSHOT_SEEN}(snapshot_id)",),
        )
        await ao.ensure_table(
            conn,
            PAGE_FETCHES,
            _PAGE_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{PAGE_FETCHES}_snapshot ON {PAGE_FETCHES}(snapshot_id)",
                f"CREATE INDEX IF NOT EXISTS ix_{PAGE_FETCHES}_page ON {PAGE_FETCHES}(page_sha256)",
            ),
        )
        await ao.ensure_table(
            conn,
            FETCH_ATTEMPTS,
            _ATTEMPT_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{FETCH_ATTEMPTS}_key ON {FETCH_ATTEMPTS}(subject_kind, subject_key, site_key)",
            ),
        )

    async def _store_pages(self, pages: Sequence[CapturedPage]) -> list[str | None]:
        """页面原文放进原文库, 返回各页的 sha256 (超限没截下正文的为 None)."""
        out: list[str | None] = []
        for page in pages:
            if self._pages is None or page.truncated or not page.body:
                out.append(None)
            else:
                out.append(await self._pages.put(page.body, page.content_type))
        return out

    async def record_observations(
        self,
        *,
        subject_kind: str,
        subject_key: str,
        observations: Sequence[SiteObservation],
        attempts: Sequence[FetchAttempt] = (),
        metadata_id: int | None = None,
        actor_id: int | None = None,
        task_id: int | None = None,
        source: str = "scrape",
        decided_by: str = "system",
    ) -> dict[str, str]:
        """一个对象 (一部片 / 一位演员) 的全部观测, 一个事务写完. 返回 ``{site_key: payload_sha256}`` (只含有快照的站).

        - 同键且哈希与当前行相同: 只写 ``snapshot_seen``; 内容不同: 追加新快照并取代旧行.
        - 空结果 (除番号外没有任何字段) 与 ``attempts`` (没找到 / 对不上 / 出错): 只写 ``fetch_attempts``, 不顶替.
        - 原文先放进原文库, 再写 ``page_fetches``.
        写失败只记 error, 返回空字典, 不抛 (第一层是旁路, 不挡刮削).
        """
        if not observations and not attempts:
            return {}
        try:
            return await self._record(
                subject_kind=subject_kind,
                subject_key=subject_key,
                observations=observations,
                attempts=attempts,
                metadata_id=metadata_id,
                actor_id=actor_id,
                task_id=task_id,
                source=source,
                decided_by=decided_by,
            )
        except Exception:
            logger.error(
                "sources record failed",
                subject_kind=subject_kind,
                subject_key=subject_key,
                sites=[o.key for o in observations],
                exc_info=True,
            )
            return {}

    async def _record(
        self,
        *,
        subject_kind: str,
        subject_key: str,
        observations: Sequence[SiteObservation],
        attempts: Sequence[FetchAttempt],
        metadata_id: int | None,
        actor_id: int | None,
        task_id: int | None,
        source: str,
        decided_by: str,
    ) -> dict[str, str]:
        usable: list[SiteObservation] = []
        empties: list[SiteObservation] = []
        for obs in observations:
            (empties if is_empty_snapshot(obs.payload) else usable).append(obs)
        encoded = await asyncio.to_thread(lambda: [_encode_payload(o.payload) for o in usable])
        page_shas = {id(o): await self._store_pages(o.pages) for o in (*usable, *empties)}
        attempt_shas = {id(a): await self._store_pages(a.pages) for a in attempts}
        conn = await self.connection()
        hashes: dict[str, str] = {}
        base = {"subject_kind": subject_kind, "subject_key": subject_key}
        ids = {"metadata_id": metadata_id, "actor_id": actor_id}

        async def write_pages(pages: Sequence[CapturedPage], shas: Sequence[str | None], **link: int) -> None:
            for page, sha in zip(pages, shas, strict=True):
                await ao.append_row(
                    conn,
                    PAGE_FETCHES,
                    {
                        "snapshot_id": None,
                        "seen_id": None,
                        "attempt_id": None,
                        **link,
                        "method": page.method,
                        "url": page.url,
                        "final_url": page.final_url,
                        "http_status": page.http_status,
                        "content_type": page.content_type,
                        "fetched_at": _iso(page.fetched_at),
                        "rendered": int(page.rendered),
                        "truncated": int(page.truncated),
                        "page_sha256": sha,
                    },
                    source=source,
                    decided_by=decided_by,
                    commit=False,
                )

        async def write_attempt(
            key: str,
            outcome: str,
            reason: str | None,
            moment: datetime,
            pages: Sequence[CapturedPage],
            shas: Sequence[str | None],
            duration_ms: int | None,
            http_status: int | None = None,
        ) -> None:
            status = http_status if http_status is not None else _last_status(pages)
            if outcome == "miss" and status is not None and status >= 400 and status != 404:
                outcome = "http_error"
            attempt_id = await ao.append_row(
                conn,
                FETCH_ATTEMPTS,
                {
                    **base,
                    **ids,
                    "site_key": key,
                    "outcome": outcome,
                    "reason": reason,
                    "http_status": status,
                    "fetched_at": _iso(moment),
                    "task_id": task_id,
                    "page_shas": _json_list([s for s in shas if s]),
                    "duration_ms": duration_ms,
                },
                source=source,
                decided_by=decided_by,
                commit=False,
            )
            await write_pages(pages, shas, attempt_id=attempt_id)

        async with self._lock:
            try:
                for obs, (sha, blob) in zip(usable, encoded, strict=True):
                    shas = page_shas[id(obs)]
                    key = {**base, "site_key": obs.key}
                    current = await ao.current_rows(conn, SNAPSHOTS, key)
                    present = [s for s in shas if s]
                    if current and current[0]["payload_sha256"] == sha:
                        seen_id = await ao.append_row(
                            conn,
                            SNAPSHOT_SEEN,
                            {
                                "snapshot_id": current[0]["id"],
                                "seen_at": _iso(obs.fetched_at),
                                "task_id": task_id,
                                "page_shas": _json_list(present),
                            },
                            source=source,
                            decided_by=decided_by,
                            commit=False,
                        )
                        await write_pages(obs.pages, shas, snapshot_id=int(current[0]["id"]), seen_id=seen_id)
                    else:
                        snapshot_id = await ao.append_row(
                            conn,
                            SNAPSHOTS,
                            {
                                **key,
                                **ids,
                                "payload_sha256": sha,
                                "payload": blob,
                                "detail_url": obs.detail_url,
                                "fetched_at": _iso(obs.fetched_at),
                                "time_basis": TIME_BASIS_OBSERVED,
                                "task_id": task_id,
                                "page_shas": _json_list(present),
                                "duration_ms": obs.duration_ms,
                                "http_status": _last_status(obs.pages),
                            },
                            key=key,
                            source=source,
                            decided_by=decided_by,
                            commit=False,
                        )
                        await write_pages(obs.pages, shas, snapshot_id=snapshot_id)
                    hashes[obs.key] = sha
                for obs in empties:
                    await write_attempt(
                        obs.key, "empty", None, obs.fetched_at, obs.pages, page_shas[id(obs)], obs.duration_ms
                    )
                for att in attempts:
                    await write_attempt(
                        att.key,
                        att.outcome,
                        att.reason,
                        att.fetched_at,
                        att.pages,
                        attempt_shas[id(att)],
                        att.duration_ms,
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return hashes

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
