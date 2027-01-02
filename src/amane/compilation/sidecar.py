"""合集功能自带的 sqlite 文件共用的连接: 首次用到才建, 单连接."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import aiosqlite

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["SidecarStore"]


class SidecarStore:
    _schema: ClassVar[tuple[str, ...]] = ()
    """建表语句, 每次打开都执行."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None

    async def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            await self._before_open()
            conn = await aiosqlite.connect(self._path)
            await conn.execute("PRAGMA journal_mode=WAL")
            for statement in self._schema:
                await conn.execute(statement)
            await self._upgrade(conn)
            await conn.commit()
            self._conn = conn
        return self._conn

    async def _before_open(self) -> None:
        """打开文件之前要做的; 抛错就不打开."""

    async def _upgrade(self, conn: aiosqlite.Connection) -> None:
        """建完表、提交之前补旧文件缺的东西."""

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
