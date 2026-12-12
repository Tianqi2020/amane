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
from compression import zstd
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiosqlite

if TYPE_CHECKING:
    from pathlib import Path

RAW_PAGES_DB_NAME = "raw-pages.db"
SCHEMA_VERSION = 1

_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_RAW_PAGES_FILES = frozenset(RAW_PAGES_DB_NAME + suffix for suffix in _SQLITE_SUFFIXES)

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

    async def _ensure(self) -> aiosqlite.Connection:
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
                            raise RuntimeError(f"{RAW_PAGES_DB_NAME} 的表结构版本 {version} 比本程序认识的新")
                        if version < SCHEMA_VERSION:
                            await conn.execute(_SCHEMA)
                            await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                            await conn.commit()
                    except BaseException:
                        await conn.close()
                        raise
                    self._conn = conn
        return self._conn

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

    async def get(self, sha256: str) -> bytes | None:
        """按哈希取回原文; 没有返回 ``None``."""
        conn = await self._ensure()
        async with conn.execute("SELECT body_zst FROM pages WHERE sha256=?", (sha256,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return await asyncio.to_thread(zstd.decompress, bytes(row[0]))

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
