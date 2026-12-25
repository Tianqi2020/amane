"""(fork) 断言「计算没结束时事件循环仍在走」的小夹具. 不比较耗时, CI 慢也不会偶发失败.

用 ``guard`` 包住要放线程的同步函数: 它先等事件循环上的心跳又走几下才真正执行. 计算若留在事件循环上, 心跳走不动, 等到放弃并记为失败.
"""

from __future__ import annotations

import asyncio
import functools
import time
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_TICKS = 3
_GIVE_UP_S = 10.0


class Heartbeat:
    def __init__(self) -> None:
        self.beats = 0
        self.alive: dict[str, bool] = {}
        """各个 ``guard`` 过的函数第一次被调用时, 事件循环是否还在走."""

    def guard[**P, R](self, function: Callable[P, R]) -> Callable[P, R]:
        name = getattr(function, "__name__", repr(function))

        @functools.wraps(function)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if name not in self.alive:
                wanted = self.beats + _TICKS
                give_up = time.monotonic() + _GIVE_UP_S
                while self.beats < wanted and time.monotonic() < give_up:
                    time.sleep(0.005)
                self.alive[name] = self.beats >= wanted
            return function(*args, **kwargs)

        return wrapper

    async def run(self) -> None:
        while True:
            await asyncio.sleep(0.005)
            self.beats += 1


@asynccontextmanager
async def heartbeat() -> AsyncIterator[Heartbeat]:
    monitor = Heartbeat()
    task = asyncio.create_task(monitor.run())
    try:
        yield monitor
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
