"""(fork) 事件循环停住时记下它停在哪.

慢日志只能看出时间花在 SQL 之外, 看不出是哪段代码占住了事件循环. 这里在循环里每隔一会记一次时间, 另起一个线程看它有没有按时更新;
没更新就把主线程停住的位置与其他在忙的线程写进日志. 日志只有代码位置, 没有变量内容.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
from pathlib import PurePath
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from types import FrameType

logger = structlog.get_logger()

_BEAT_S = 0.5
_STALL_S = 3.0
_DEPTH = 15
_MAX_THREADS = 8
_IDLE = frozenset({"wait", "get", "_worker", "select", "poll", "accept", "recv", "recv_into", "read", "_wait"})
"""等着的线程停在这些函数里."""


async def watch_event_loop(*, beat: float = _BEAT_S, stall: float = _STALL_S) -> None:
    """运行到被取消为止. 停住满 ``stall`` 秒记一次, 还没恢复就隔一倍的时间再记."""
    watch = _Watch(threading.get_ident(), beat, stall)
    threading.Thread(target=watch.run, name="loop-watch", daemon=True).start()
    try:
        while True:
            watch.beat()
            await asyncio.sleep(beat)
    finally:
        watch.stopped.set()


class _Watch:
    def __init__(self, loop_thread: int, beat: float, stall: float) -> None:
        self._loop_thread = loop_thread
        self._interval = beat
        self._stall = stall
        self._last = time.monotonic()
        self._next = stall
        self.stopped = threading.Event()

    def beat(self) -> None:
        now = time.monotonic()
        if self._next > self._stall:  # 这次停住记过了
            logger.warning("event loop resumed", blocked_s=round(now - self._last, 1))
        self._last, self._next = now, self._stall

    def run(self) -> None:
        looked = time.monotonic()
        while not self.stopped.wait(self._interval):
            now = time.monotonic()
            late, looked = now - looked, now
            blocked = now - self._last
            if blocked < self._next:
                continue
            self._next = blocked * 2
            frames = sys._current_frames()
            logger.warning(
                "event loop blocked",
                blocked_s=round(blocked, 1),
                # 本线程也晚了, 就是整个进程没得到 CPU (或解释器锁被占着), 不一定怪主线程停住的那一行.
                watcher_late_s=round(max(0.0, late - self._interval), 1),
                stack=_stack(frames.get(self._loop_thread)),
                busy_threads=_busy(frames, skip={self._loop_thread, threading.get_ident()}),
            )


def _place(frame: traceback.FrameSummary) -> str:
    return f"{'/'.join(PurePath(frame.filename).parts[-3:])}:{frame.lineno} {frame.name}"


def _stack(frame: FrameType | None, limit: int = _DEPTH) -> list[str]:
    """由外到内, 最后一项是停住的位置. 不读源码: 停住时磁盘可能也忙."""
    if frame is None:
        return []
    inner_first = traceback.StackSummary.extract(traceback.walk_stack(frame), limit=limit, lookup_lines=False)
    return [_place(item) for item in reversed(inner_first)]


def _busy(frames: dict[int, FrameType], *, skip: set[int]) -> list[str]:
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    busy = [
        f"{names.get(ident, ident)}: {_stack(frame, 1)[0]}"
        for ident, frame in frames.items()
        if ident not in skip and frame.f_code.co_name not in _IDLE
    ]
    return busy[:_MAX_THREADS]
