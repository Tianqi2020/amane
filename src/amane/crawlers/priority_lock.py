"""(fork) 带优先级的信号量: 主机门 (``archive.ArchiveGate``) 用它排队, 让演员刮削的请求先于影片刮削拿到下一个发出时刻.

只改「谁先拿到名额」, 不改门的限速 (间隔、在途上限、冷却都在门里, 与这里无关). 排队规则:

- 优先级高的先取, 同一优先级按先来后到 (与 ``asyncio.Lock`` / ``Semaphore`` 的 FIFO 一致).
- 防饿死: 低优先级的等待者等满 ``AGING_SECONDS`` 秒后按高优先级算, 此后与高优先级的按先来后到排, 影片请求不会被演员请求无限挤后.
- 所有等待者优先级相同 (含功能关闭) 时与旧的 FIFO 完全一致.
"""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from typing import Protocol

AGING_SECONDS = 60.0
"""低优先级等待者等满这么久后与高优先级同级."""

actor_request: ContextVar[bool] = ContextVar("amane_actor_request", default=False)
"""当前上下文是不是演员刮削发出的请求 (``ActorCrawler.fetch`` 里置位); 主机门据此给请求定优先级."""


class _Waiter:
    __slots__ = ("future", "high", "since")

    def __init__(self, future: asyncio.Future[None], high: bool, since: float) -> None:
        self.future = future
        self.high = high
        self.since = since


class PrioritySemaphore:
    def __init__(self, value: int = 1) -> None:
        self._value = value
        self._waiters: list[_Waiter] = []  # 按到达顺序

    def locked(self) -> bool:
        return self._value <= 0

    async def acquire(self, *, high: bool = False) -> None:
        if self._value > 0 and not self._waiters:
            self._value -= 1
            return
        waiter = _Waiter(asyncio.get_running_loop().create_future(), high, time.monotonic())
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

    def _wake(self) -> None:
        while self._value > 0 and self._waiters:
            now = time.monotonic()
            # 高优先级 (或已等满 AGING_SECONDS) 的排前, 同级按到达顺序 (列表本身有序, min 取首个最小者)
            best = min(self._waiters, key=lambda w: 0 if (w.high or now - w.since >= AGING_SECONDS) else 1)
            self._waiters.remove(best)
            if best.future.done():
                continue
            self._value -= 1
            best.future.set_result(None)


class _NameFetcher[T](Protocol):
    async def fetch(self, name: str, /) -> T: ...


async def fetch_as_actor[T](crawler: _NameFetcher[T], name: str) -> T:  # (fork)
    """调用演员来源的 ``fetch`` 并标为演员请求: 子类重写了 ``fetch`` (sougouwiki / avwiki_perfect) 也盖得住."""
    token = actor_request.set(True)
    try:
        return await crawler.fetch(name)
    finally:
        actor_request.reset(token)
