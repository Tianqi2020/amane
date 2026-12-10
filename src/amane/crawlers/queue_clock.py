"""主机门前排队时间的计量: 让调用方的总时限只算「自己在做事」的时间, 不算在共享门前等别人的时间.

门 (``archive.ArchiveGate``) 在等锁前后向当前上下文里的 ``QueueClock`` 记一笔; 没有设置时间钟的调用 (不在兜底第三段里)
什么都不记. 第三段在创建每个站的取回子任务前设置一个时间钟 (``bind_queue_clock``), 子任务继承该上下文, 门里记的排队时间
就归到那个站名下.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator


class QueueClock:
    """累计一个取回任务在共享门前排队的秒数."""

    def __init__(self) -> None:
        self._total = 0.0
        self._since: float | None = None
        self.abort: str | None = None
        """门放弃这个任务最近一次请求的原因 (``queue_timeout`` 排队超限 / ``cooldown`` 门在限速冷却); 之后有请求在门里成功就清掉,
        所以只有最终失败确实出在门上时才留着."""

    def begin(self, now: float | None = None) -> None:
        self._since = time.monotonic() if now is None else now

    def end(self, now: float | None = None) -> None:
        if self._since is not None:
            self._total += (time.monotonic() if now is None else now) - self._since
            self._since = None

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
