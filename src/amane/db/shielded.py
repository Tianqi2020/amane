"""取消安全的数据库会话 (台账 Q85).

取消落在语句执行中途时, SQLAlchemy 把连接判为失效, aiosqlite 层的写事务与写锁遗留, 其它连接写库一直
``database is locked`` (关停取消在跑任务、界面取消任务都会触发). 这里让每次数据库操作跑完再把取消送达,
取消只在事务边界 (两次操作之间) 生效; 会话关闭 (``close`` / ``__aexit__``) 本身已由 SQLAlchemy 屏蔽取消.
"""

from __future__ import annotations

import asyncio
import functools
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlmodel.ext.asyncio.session import AsyncSession

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = structlog.get_logger()

CANCEL_GRACE_S = 3.0
"""取消到来后操作仍未结束时, 过这么久记一条 error (正常语句毫秒级), 但仍继续等."""
CANCEL_WAIT_LIMIT_S = 40.0
"""等待操作结束的上限. SQLite 语句总会结束 (忙等上限 30 秒), 超过此值只可能是非 SQLite 的挂死 (如被替换的桩),
此时才真取消, 让关停不至于无限等.

不选 ``sqlite3.interrupt()``: 取消到来时手里只有一个待等的 awaitable, 拿不到底层连接; 而语句本身总会自行结束."""


CANCEL_REAP_S = 2.0
"""放弃等待并取消内层之后, 再有界地等它收尾这么久, 免得会话关闭与仍在用连接的内层同时操作连接."""


def _retrieve_late_result(task: asyncio.Future[Any]) -> None:
    """等不到收尾而丢下的内层, 结束时取走它的异常, 免得 "exception was never retrieved"."""
    if not task.cancelled():
        task.exception()


async def _reap(task: asyncio.Future[Any]) -> None:
    """有界地等已被取消的内层收尾; 期间再来的取消不让它提前返回 (外层本来就要重抛取消)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CANCEL_REAP_S
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            task.add_done_callback(_retrieve_late_result)
            return
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            continue


async def run_uncancellable[T](awaitable: Awaitable[T]) -> T:
    """让一次数据库操作跑完再把取消送达: 取消到来时等操作结束, 再重新抛出 ``CancelledError``."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            raise
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        warned = False
        while not task.done():
            waited = loop.time() - t0
            if waited >= CANCEL_WAIT_LIMIT_S:
                task.cancel()
                await _reap(task)
                logger.error(
                    "database operation still running after cancellation, giving up; "
                    "the database may stay locked until amane is restarted, please restart it",
                    waited_s=round(waited, 1),
                    settled=task.done(),
                )
                break
            stop_at = CANCEL_WAIT_LIMIT_S if warned else min(CANCEL_GRACE_S, CANCEL_WAIT_LIMIT_S)
            try:
                await asyncio.wait({task}, timeout=max(stop_at - waited, 0.001))
            except asyncio.CancelledError:
                continue  # 再次被取消: 仍等操作结束
            if not task.done() and not warned and loop.time() - t0 >= CANCEL_GRACE_S:
                warned = True
                logger.warning("database operation still running after cancellation, waiting", waited_s=CANCEL_GRACE_S)
        if task.done() and not task.cancelled():
            task.exception()  # 取走结果, 免得 "never retrieved" 警告; 取消优先送达
        raise


# 会触达连接的会话方法.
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

_SHIELDED_CONNECTION_METHODS = ("execute", "exec_driver_sql", "scalar", "scalars", "run_sync")


class _ShieldedConnection:
    """``session.connection()`` 返回的连接外壳: 经它执行的语句同样不被取消打断; 其余属性原样代理.

    调用方按 ``AsyncConnection`` 使用它 (见 ``ShieldedSession.connection`` 的 ``cast``), 这里只覆盖上面列出的方法."""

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


#: 写会话 ``info`` 里的提交前钩子 (``async (session) -> None``) 的键: ``commit()`` 先 flush、调它、再真提交, 钩子里的写入
#: 与本事务同提交同回滚 (演员入队用它, 见 ``Repository._write_session``).
PRE_COMMIT_KEY = "pre_commit_hook"


#: (fork) 写会话 ``info`` 里的提交后回调键 (``() -> None``): 每次真提交成功后调, 写入代数用它.
POST_COMMIT_KEY = "post_commit_hook"


class ShieldedSession(AsyncSession):
    """语句与事务操作不被取消打断的会话, 取消改在操作之间生效 (见 ``run_uncancellable``)."""

    async def commit(self) -> None:
        """flush、提交前钩子、真提交三段写进一个协程, 整体放进一次 ``run_uncancellable``: 取消只能落在整个提交之前或之后,
        不会停在中间 (Q85). 钩子每次提交都跑 (``get`` 不 ``pop``): 同一会话提交两次, 两次新建的演员都要入队."""

        async def run() -> None:
            hook = self.info.get(PRE_COMMIT_KEY)
            if hook is not None:
                await AsyncSession.flush(self)
                await hook(self)
            await AsyncSession.commit(self)
            done = self.info.get(POST_COMMIT_KEY)
            if done is not None:  # (fork)
                done()

        await run_uncancellable(run())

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
    if _name == "commit":
        continue  # 上面单独定义 (带提交前钩子)
    assert hasattr(AsyncSession, _name), f"AsyncSession 没有 {_name}: 取消屏蔽列表需随 SQLAlchemy 升级更新"
    setattr(ShieldedSession, _name, _shield_method(_name))


def new_session(engine: AsyncEngine) -> ShieldedSession:
    """全仓唯一的写库会话工厂: 提交后仍可读取实例属性, 且取消不打断语句."""
    return ShieldedSession(engine, expire_on_commit=False)
