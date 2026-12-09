from __future__ import annotations

import asyncio
import functools
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from sqlmodel.ext.asyncio.session import AsyncSession

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator

    from sqlalchemy.ext.asyncio import AsyncConnection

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


CANCEL_GRACE_S = 3.0
"""取消到来后最多再等这么久让数据库操作自己跑完; 正常语句毫秒级, 只有操作卡死才会走到超时, 之后放弃等待并取消它."""


async def run_uncancellable[T](awaitable: Awaitable[T]) -> T:
    """让一次数据库操作跑完再把取消送达: 取消到来时等操作结束 (至多 ``CANCEL_GRACE_S``), 再重新抛出 ``CancelledError``.

    取消落在语句执行中途时, SQLAlchemy 把连接判为失效, aiosqlite 层的写事务与写锁遗留, 其它连接写库一直
    ``database is locked`` (台账 Q85). 取消只在事务边界 (两次操作之间) 生效.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            raise
        if not task.done():
            deadline = asyncio.get_running_loop().time() + CANCEL_GRACE_S
            while not task.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    task.cancel()
                    break
                try:
                    await asyncio.wait({task}, timeout=remaining)
                except asyncio.CancelledError:
                    continue  # 再次被取消: 仍等到期限
        if task.done() and not task.cancelled():
            task.exception()  # 取走结果, 免得 "never retrieved" 警告; 取消优先送达
        raise


# 会触达连接的会话方法; ``close`` / ``__aexit__`` 本身已由 SQLAlchemy 屏蔽取消.
_SHIELDED_SESSION_METHODS = (
    "exec",
    "execute",
    "scalar",
    "scalars",
    "get",
    "get_one",
    "merge",
    "refresh",
    "delete",
    "flush",
    "commit",
    "rollback",
    "run_sync",
)

_SHIELDED_CONNECTION_METHODS = ("execute", "exec_driver_sql", "scalar", "scalars", "stream", "run_sync")


class _ShieldedConnection:
    """``session.connection()`` 返回的连接外壳: 经它执行的语句同样不被取消打断."""

    def __init__(self, inner: AsyncConnection) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name in _SHIELDED_CONNECTION_METHODS:

            @functools.wraps(attr)
            async def call(*args: Any, **kwargs: Any) -> Any:
                return await run_uncancellable(attr(*args, **kwargs))

            return call
        return attr


class ShieldedSession(AsyncSession):
    """语句与事务操作不被取消打断的会话, 取消改在操作之间生效 (见 ``run_uncancellable``)."""

    async def connection(self, *args: Any, **kwargs: Any) -> AsyncConnection:  # pyright: ignore[reportIncompatibleMethodOverride]
        inner = await run_uncancellable(super().connection(*args, **kwargs))
        return cast("AsyncConnection", _ShieldedConnection(inner))


def _shield_method(name: str) -> Callable[..., Any]:
    @functools.wraps(getattr(AsyncSession, name))
    async def method(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        # 调用时才取基类方法, 测试里对 AsyncSession 的打桩照常生效.
        return await run_uncancellable(getattr(AsyncSession, name)(self, *args, **kwargs))

    return method


for _name in _SHIELDED_SESSION_METHODS:
    if hasattr(AsyncSession, _name):
        setattr(ShieldedSession, _name, _shield_method(_name))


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
