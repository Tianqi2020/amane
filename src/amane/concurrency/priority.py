"""(fork) 带优先级的信号量: 限速门 (主机门、站点并发名额、带抖动的限速器) 前排队时, 谁先拿到下一个名额.

只改「谁先拿到名额」, 不改门的限速 (间隔、在途上限、冷却都在门里). 排队规则:

- 任务优先级 (``task_priority``, worker 按任务的 ``priority`` 绑定; 不在任务里为 0) 高的先取: 用户手动点的任务 (``worker.interactive_priority``)
  排在批量刮削前面, 补抓 (-2) 排在最后. 限速放到项目层后, 等同一个桶的任务可能有上百个, 不按优先级的话手动点的任务要排在它们全部后面.
- 同一任务优先级内, ``high`` (演员刮削的请求, 主机门开了 ``actor_first`` 时) 先取; 防饿死: 不是 ``high`` 的等待者等满 ``AGING_SECONDS``
  秒后按 ``high`` 算, 影片请求不会被演员请求无限挤后.
- 其余按先来后到 (与 ``asyncio.Lock`` / ``Semaphore`` 的 FIFO 一致); 所有等待者优先级相同时与 FIFO 完全一致.

不导入 amane 的其它模块 (``net`` 与 ``crawlers`` 都从这里导入).
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

AGING_SECONDS = 60.0
"""不是 ``high`` 的等待者等满这么久后与 ``high`` 同级 (只在同一任务优先级内比)."""

task_priority: ContextVar[int] = ContextVar("amane_task_priority", default=0)
"""当前上下文所属任务的优先级 (worker 绑定); 子任务复制上下文后沿用."""


@contextmanager
def bind_task_priority(priority: int) -> Generator[None]:
    token = task_priority.set(priority)
    try:
        yield
    finally:
        task_priority.reset(token)


class _Waiter:
    __slots__ = ("future", "high", "priority", "since")

    def __init__(self, future: asyncio.Future[None], high: bool, priority: int, since: float) -> None:
        self.future = future
        self.high = high
        self.priority = priority
        self.since = since


class PrioritySemaphore:
    def __init__(self, value: int = 1) -> None:
        self._value = value
        self._waiters: list[_Waiter] = []  # 按到达顺序

    def locked(self) -> bool:
        return self._value <= 0

    @property
    def waiting(self) -> int:
        """排队中的等待者个数 (状态接口用)."""
        return sum(1 for w in self._waiters if not w.future.done())

    async def acquire(self, *, high: bool = False, priority: int | None = None) -> None:
        """``priority`` 不给时取当前任务的优先级 (``task_priority``)."""
        if self._value > 0 and not self._waiters:
            self._value -= 1
            return
        rank = task_priority.get() if priority is None else priority
        waiter = _Waiter(asyncio.get_running_loop().create_future(), high, rank, time.monotonic())
        self._waiters.append(waiter)
        try:
            await waiter.future
        except BaseException:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            elif waiter.future.done() and not waiter.future.cancelled():
                self.release()  # 名额已分给它但它被取消了: 还回去
            if self._value > 0 and self._waiters:
                self._wake()
            raise

    def release(self) -> None:
        self._value += 1
        self._wake()

    def add_seats(self, change: int) -> None:
        """名额增加或减少 ``change`` 个. 减少时不打断已经占用的, 归还之后才生效."""
        self._value += change
        self._wake()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *_: object) -> None:
        self.release()

    def _wake(self) -> None:
        while self._value > 0 and self._waiters:
            now = time.monotonic()
            # 任务优先级高的排前; 同级里 high (或已等满 AGING_SECONDS) 的排前; 再同级按到达顺序 (列表本身有序, min 取首个最小者)
            best = min(
                self._waiters,
                key=lambda w: (-w.priority, 0 if (w.high or now - w.since >= AGING_SECONDS) else 1),
            )
            self._waiters.remove(best)
            if best.future.done():
                continue
            self._value -= 1
            best.future.set_result(None)
