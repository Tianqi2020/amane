"""主机门前排队时间的计量: 让调用方的总时限只算「自己在做事」的时间, 不算在共享门前等别人的时间.

门 (``archive.ArchiveGate``) 在等锁前后向当前上下文里的 ``QueueClock`` 记一笔; 没有设置时间钟的调用 (不在兜底第三段里)
什么都不记. 第三段在创建每个站的取回子任务前设置一个时间钟 (``bind_queue_clock``), 子任务继承该上下文, 门里记的排队时间
就归到那个站名下.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ..concurrency.net_activity import net_waiting  # (fork) 任务层让位

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from ..concurrency.priority import PrioritySemaphore


class QueueClock:
    """累计一个取回任务在共享门前排队的秒数."""

    def __init__(self) -> None:
        self._total = 0.0
        self._since: float | None = None
        self.allowed = 0.0
        """(fork, Q230) 调用方的排队上限至少放宽到累计这么多秒 (见 ``allow``)."""
        self.abort: str | None = None
        """门放弃这个任务最近一次请求的原因 (``queue_timeout`` 排队超限 / ``cooldown`` 门在限速冷却); 之后有请求在门里成功就清掉,
        所以只有最终失败确实出在门上时才留着."""

    def begin(self, now: float | None = None) -> None:
        self._since = time.monotonic() if now is None else now

    def end(self, now: float | None = None) -> None:
        if self._since is not None:
            self._total += (time.monotonic() if now is None else now) - self._since
            self._since = None

    def allow(self, seconds: float) -> None:
        """(fork, Q230) 从现在起至少还可以再排 ``seconds`` 秒; 只放宽设了排队上限的调用 (``handlers/actor_defer.py``)."""
        self.allowed = max(self.allowed, self.waited() + seconds)

    @property
    def queueing(self) -> bool:
        return self._since is not None

    def waited(self, now: float | None = None) -> float:
        """累计排队秒数 (含正在进行的一次)."""
        current = time.monotonic() if now is None else now
        return self._total + (max(0.0, current - self._since) if self._since is not None else 0.0)


_CLOCK: ContextVar[QueueClock | None] = ContextVar("amane_queue_clock", default=None)


def current_queue_clock() -> QueueClock | None:
    return _CLOCK.get()


@contextmanager
def bind_queue_clock(clock: QueueClock) -> Generator[QueueClock]:
    """在块内创建的任务 (``asyncio.create_task`` 复制当前上下文) 里, 门前排队时间记到 ``clock``."""
    token = _CLOCK.set(clock)
    try:
        yield clock
    finally:
        _CLOCK.reset(token)


@contextmanager
def queue_wait() -> Generator[None]:
    """(fork) 块内的等待记进当前上下文的 ``QueueClock`` (没有时间钟、或已在记排队时什么都不做): 包住「等锁 / 等信号量」的那一步 (只包等待, 不包持有).

    浏览器 / solver 的 scope 锁与全局信号量用它, 否则 javlibrary 在 solver 前排队的时间会被当成自己的取回用时, 撞上第三段的取回时限.
    同时记进本任务的排队数 (``concurrency/net_activity``): 请求全在排队时 worker 让出工作位, 与有没有时间钟无关.
    """
    with net_waiting():
        clock = current_queue_clock()
        if clock is None or clock.queueing:
            yield
            return
        clock.begin()
        try:
            yield
        finally:
            clock.end()


@asynccontextmanager
async def queued_semaphore(semaphore: asyncio.Semaphore | PrioritySemaphore) -> AsyncGenerator[None]:
    """(fork) ``async with semaphore`` 的替身: 取得信号量之前的等待记进 ``QueueClock``, 持有期间不记."""
    with queue_wait():
        await semaphore.acquire()
    try:
        yield
    finally:
        semaphore.release()
