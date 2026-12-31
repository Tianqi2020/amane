"""详情页原文库. 独立 SQLite (``raw-pages.db``), 不写入主 ``amane.db``, 不经 Alembic.

表 ``pages`` 按原文字节的 sha256 去重: 同一份原文只存一次, zstd 压缩 (Python 3.14 标准库 ``compression.zstd``).
页面观测本身 (哪个网址、什么时候、状态码) 不在这里, 由第一层的 ``page_fetches`` 记, 再用 sha256 指向本库.

表结构版本用 ``PRAGMA user_version`` 自管; 会话级单连接 (aiosqlite 内部串行化), 首次用到才建文件.
压缩与解压放进线程池, 不阻塞事件循环.

原文可能带登录账号信息: 本库只留本机, 导出、备份、诊断包一律不带 (``is_raw_pages_file`` 是各出口共用的判定),
数据管理页归「受保护」, 不提供清空.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from compression import zstd
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiosqlite

from ..store_backup import backup_if_outdated
from .safeopen import OpenBackoff, open_guarded, too_new

if TYPE_CHECKING:
    from pathlib import Path

RAW_PAGES_DB_NAME = "raw-pages.db"
SCHEMA_VERSION = 1

_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_RAW_PAGES_FILES = frozenset(RAW_PAGES_DB_NAME + suffix for suffix in _SQLITE_SUFFIXES)

_IN_CHUNK = 500
"""IN 列表每批的绑定数 (SQLite 单条语句的变量数有上限)."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    sha256        TEXT PRIMARY KEY,
    body_zst      BLOB NOT NULL,
    size          INTEGER NOT NULL,
    content_type  TEXT,
    first_seen_at TEXT NOT NULL
) WITHOUT ROWID
"""


def is_raw_pages_file(name: str) -> bool:
    """文件名是否属于原文库 (含 WAL / SHM / journal 旁路文件); 导出、备份、诊断包打包时用它排除."""
    return name.lower() in _RAW_PAGES_FILES


def sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class RawPageStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._backoff = OpenBackoff(RAW_PAGES_DB_NAME)

    @property
    def path(self) -> str:
        return self._db_path

    async def _ensure(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    self._backoff.check()
                    try:
                        self._conn = await self._open()
                    except Exception as exc:
                        raise self._backoff.fail(exc) from exc
        return self._conn

    async def _open(self) -> aiosqlite.Connection:
        conn = await open_guarded(self._db_path, RAW_PAGES_DB_NAME, frozenset({"pages"}))
        try:
            async with conn.execute("PRAGMA user_version") as cur:
                row = await cur.fetchone()
            version = int(row[0]) if row else 0
            if version > SCHEMA_VERSION:
                raise too_new(RAW_PAGES_DB_NAME, version, SCHEMA_VERSION)
            await asyncio.to_thread(backup_if_outdated, self._db_path, SCHEMA_VERSION)  # (fork) 做不成就不升级
            await conn.execute("PRAGMA journal_mode=WAL")
            if version < SCHEMA_VERSION:
                await conn.execute(_SCHEMA)
                await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                await conn.commit()
        except BaseException:
            await conn.close()
            raise
        return conn

    async def put(self, body: bytes, content_type: str | None = None) -> str:
        """存一份原文, 返回它的 sha256; 已有同哈希的不重复存 (保留最早那条的 ``first_seen_at`` 与类型)."""
        sha, packed = await asyncio.to_thread(lambda: (sha256_hex(body), zstd.compress(body)))
        conn = await self._ensure()
        async with self._lock:
            await conn.execute(
                "INSERT OR IGNORE INTO pages (sha256, body_zst, size, content_type, first_seen_at) VALUES (?, ?, ?, ?, ?)",
                (sha, packed, len(body), content_type, datetime.now(UTC).isoformat(timespec="seconds")),
            )
            await conn.commit()
        return sha

    async def put_many(self, items: Sequence[tuple[bytes, str | None]]) -> list[str]:
        """一批原文一个事务存完 (压缩放线程池); 返回各自的 sha256, 已有同哈希的不重复存."""
        if not items:
            return []
        packed = await asyncio.to_thread(
            lambda: [(sha256_hex(body), zstd.compress(body), len(body)) for body, _ in items]
        )
        conn = await self._ensure()
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        async with self._lock:
            try:
                for (sha, blob, size), (_body, content_type) in zip(packed, items, strict=True):
                    await conn.execute(
                        "INSERT OR IGNORE INTO pages (sha256, body_zst, size, content_type, first_seen_at) VALUES (?, ?, ?, ?, ?)",
                        (sha, blob, size, content_type, stamp),
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return [sha for sha, _blob, _size in packed]

    async def get(self, sha256: str) -> bytes | None:
        """按哈希取回原文; 没有返回 ``None``."""
        conn = await self._ensure()
        async with conn.execute("SELECT body_zst FROM pages WHERE sha256=?", (sha256,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return await asyncio.to_thread(zstd.decompress, bytes(row[0]))

    async def stored_rows(self, shas: Sequence[str]) -> list[dict[str, Any]]:
        """按哈希取库里存着的行 (压缩态原样, 不解压): ``sha256`` / ``body_zst`` / ``size`` / ``content_type`` / ``first_seen_at``. 清理打包与统计用."""
        conn = await self._ensure()
        out: list[dict[str, Any]] = []
        for start in range(0, len(shas), _IN_CHUNK):
            chunk = list(shas[start : start + _IN_CHUNK])
            marks = ",".join("?" * len(chunk))
            async with conn.execute(
                f"SELECT sha256, body_zst, size, content_type, first_seen_at FROM pages WHERE sha256 IN ({marks})",
                chunk,
            ) as cur:
                out.extend(
                    {
                        "sha256": r[0],
                        "body_zst": bytes(r[1]),
                        "size": r[2],
                        "content_type": r[3],
                        "first_seen_at": r[4],
                    }
                    for r in await cur.fetchall()
                )
        return out

    async def list_shas(self, after: str | None, limit: int) -> list[str]:
        """按哈希升序取一批 (``after`` 之后, 不含); 逐批扫全库时用 (孤儿原文对账)."""
        conn = await self._ensure()
        async with conn.execute(
            "SELECT sha256 FROM pages WHERE sha256 > ? ORDER BY sha256 LIMIT ?", (after or "", limit)
        ) as cur:
            return [str(r[0]) for r in await cur.fetchall()]

    async def stored_sizes(self, shas: Sequence[str]) -> dict[str, int]:
        """这些哈希在库里占的字节数 (压缩后); 库里没有的不在结果里. 清理预览用."""
        conn = await self._ensure()
        out: dict[str, int] = {}
        for start in range(0, len(shas), _IN_CHUNK):
            chunk = list(shas[start : start + _IN_CHUNK])
            marks = ",".join("?" * len(chunk))
            async with conn.execute(
                f"SELECT sha256, LENGTH(body_zst) FROM pages WHERE sha256 IN ({marks})", chunk
            ) as cur:
                out.update({r[0]: int(r[1]) for r in await cur.fetchall()})
        return out

    async def delete(self, shas: Sequence[str]) -> int:
        """删掉这些哈希的原文, 返回实际删掉的条数. 只给来源库保留期清理用 (清理前已打进回收包); 其余路径不删原文."""
        if not shas:
            return 0
        conn = await self._ensure()
        deleted = 0
        async with self._lock:
            try:
                for start in range(0, len(shas), _IN_CHUNK):
                    chunk = list(shas[start : start + _IN_CHUNK])
                    cur = await conn.execute(f"DELETE FROM pages WHERE sha256 IN ({','.join('?' * len(chunk))})", chunk)
                    deleted += cur.rowcount
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return deleted

    async def restore_rows(self, rows: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
        """把 ``stored_rows`` 取出的行放回 (已有同哈希的不覆盖); 返回 ``(放回条数, 已有而跳过条数)``."""
        if not rows:
            return 0, 0
        conn = await self._ensure()
        inserted = 0
        async with self._lock:
            try:
                for row in rows:
                    cur = await conn.execute(
                        "INSERT OR IGNORE INTO pages (sha256, body_zst, size, content_type, first_seen_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (row["sha256"], row["body_zst"], row["size"], row.get("content_type"), row["first_seen_at"]),
                    )
                    inserted += cur.rowcount
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return inserted, len(rows) - inserted

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
