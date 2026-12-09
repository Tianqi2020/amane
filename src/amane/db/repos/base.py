from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncGenerator, Callable, Iterator

    from sqlmodel.ext.asyncio.session import AsyncSession

    from ...config.manager import RatingConfig
    from ..embeddings import EmbeddingStore
    from ..repository import MediaChangeHook

# SQLite 单条语句的绑定变量上限 (3.32+ 为 32766). 500 给语句里其它占位留余量.
SQL_IN_CHUNK_SIZE = 500


def chunks[T](items: list[T]) -> Iterator[list[T]]:
    """按 ``SQL_IN_CHUNK_SIZE`` 分批绑定数量随数据增长的 id 列表.

    整批 id 放进一条语句会超过 SQLite 的绑定变量上限, 报 ``too many SQL variables``.
    """
    for start in range(0, len(items), SQL_IN_CHUNK_SIZE):
        yield items[start : start + SQL_IN_CHUNK_SIZE]


async def acquire_write_lock(session: AsyncSession) -> None:
    """读改写路径先取得写锁, 使判定与写入同处一个事务.

    pysqlite 只在 DML 前发出 ``BEGIN``, 纯 SELECT 落在事务之外, 先查后写的判定会被并发
    提交绕开. 会话此前不得已有未结束的事务, 临界区内不允许出现联网或磁盘等待.
    见 docs/dev/database.md.
    """
    connection = await session.connection()
    await connection.exec_driver_sql("BEGIN IMMEDIATE")


class RepositoryMixinBase:
    """子类须提供 ``_session()`` 与所属主数据库的写入锁."""

    _write_lock: asyncio.Lock
    # 向量 sidecar 与图片变化通知的钩子; 仅条目写路径与级联删除使用.
    _embeddings: EmbeddingStore | None
    _media_hook: MediaChangeHook | None
    # 读取当前热配置的评分段; None 时按 priority 派生 (等同未启用综合评分).
    _rating_config: Callable[[], RatingConfig] | None
    # 请求分组计数变化的通知钩子 (运行时挂接到推送节流); None 时不通知.
    _group_notifier: Callable[[list[int]], None] | None

    def _session(self) -> AsyncSession:
        raise NotImplementedError

    @asynccontextmanager
    async def _write_session(self) -> AsyncGenerator[AsyncSession]:
        async with self._write_lock, self._session() as session:
            yield session

    async def notify_media_changed(self, metadata_id: int) -> None:
        raise NotImplementedError
