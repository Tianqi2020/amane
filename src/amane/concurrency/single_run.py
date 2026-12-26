"""(fork) 同一时间只算一份的读取: 整机变慢时, 页面定时重取的请求不会越积越多, 占满数据库连接."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["SingleRun"]


class SingleRun[T]:
    """正在算的那份开始读数据之后才到的请求, 一起等下一份: 它们可能刚改过数据, 拿正在算的那份会看到改动之前的样子.

    因此任何时候最多一份在算、一份在等. 算的那份不随某个请求断开而取消; 出错时等它的请求都收到同一个错误, 下一份照常重算.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._running: asyncio.Task[T] | None = None
        self._next: asyncio.Task[T] | None = None

    async def run(self, produce: Callable[[], Awaitable[T]]) -> T:
        if self._next is None or self._next.done():  # done: 等上一份时被取消 (只在程序关闭时)
            self._next = asyncio.create_task(self._compute(self._running, produce), name=self._name)
        return await asyncio.shield(self._next)

    async def _compute(self, previous: asyncio.Task[T] | None, produce: Callable[[], Awaitable[T]]) -> T:
        if previous is not None:
            await asyncio.wait({previous})  # 只等它结束, 不管成败
        self._running, self._next = self._next, None
        try:
            return await produce()
        finally:
            self._running = None
