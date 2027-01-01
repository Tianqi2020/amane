"""(fork, Q425) 片库读写卡住 (网络盘不响应) 时任务怎么办. 读和写分开:

- 只读、还没开始改盘的查询: 超时放下不等 (``detached.within`` / ``progressing``), 按盘没有响应处理.
- 写, 以及写到一半时的查询: 线程可能还在改 NAS 上的文件, 放下重做会撞上半截状态, 只能一直等.
  ``watched`` 登记正在做的读写, 久无进展的由 ``app/stall_monitor.py`` 告警; 新的写任务在起跑前推迟.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..utils.path import path_is_under
from .detached import _HELD_OFF, Stalled, _abandon, _drive, _gate, progressing, within

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Generator, Iterable

DEFAULT_LIMIT_S = 30.0


def _default_limit() -> float:
    return DEFAULT_LIMIT_S


_source: list[Callable[[], float]] = [_default_limit]
_writing: contextvars.ContextVar[bool] = contextvars.ContextVar("stall_writing", default=False)
_step: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar("stall_step", default=None)
_lock = threading.Lock()


class _Entry:
    __slots__ = ("beat", "paths")

    def __init__(self) -> None:
        self.paths: list[Path] = []
        self.beat = time.monotonic()


_entries: dict[int, _Entry] = {}
"""线程号 → 它正在做的读写. 一个线程一条: 里层的读写进出都算外层有进展."""


def use_limit(source: Callable[[], float] | None) -> None:
    """时限从哪里取 (设置 ``worker.library_io_timeout_seconds``); ``None`` 用默认值."""
    _source[0] = source if source is not None else _default_limit


def limit() -> float:
    return _source[0]()


@contextmanager
def watched(*paths: Path) -> Generator[None]:
    """在工作线程里包住一段读写. 久没有进展 (进出里层的 ``watched`` 或调 ``beat``) 就算卡住."""
    ident = threading.get_ident()
    with _lock:
        entry = _entries.get(ident)
        created = entry is None
        if entry is None:
            entry = _entries[ident] = _Entry()
        mark = len(entry.paths)
        entry.paths.extend(paths)
        entry.beat = time.monotonic()
    try:
        yield
    finally:
        with _lock:
            del entry.paths[mark:]
            entry.beat = time.monotonic()
            if created:
                _entries.pop(ident, None)


def beat() -> None:
    """费时的循环每做完一小步调一次 (一块、一项): 说明盘还在响应."""
    if (entry := _entries.get(threading.get_ident())) is not None:
        entry.beat = time.monotonic()
    if (step := _step.get()) is not None:
        step()


def watching[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """给一个同步的写盘函数套上 ``watched``, 路径取参数里的 ``Path``."""

    @functools.wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        with watched(*(a for a in (*args, *kwargs.values()) if isinstance(a, Path))):
            return fn(*args, **kwargs)

    return call


def stuck() -> list[Path]:
    """超过时限没有进展的读写涉及的路径."""
    horizon = time.monotonic() - limit()
    with _lock:
        return [path for entry in _entries.values() if entry.beat <= horizon for path in entry.paths]


def held_up(roots: Iterable[str | Path]) -> bool:
    """``roots`` 下面有卡住的读写."""
    paths = stuck()
    return any(path_is_under(path, root) for root in roots for path in paths) if paths else False


def writes[**P, R](fn: Callable[P, Coroutine[Any, Any, R]]) -> Callable[P, Coroutine[Any, Any, R]]:
    """从这里起在改盘: 里面的查询不再放下不等."""

    @functools.wraps(fn)
    async def call(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _writing.set(True)
        try:
            return await fn(*args, **kwargs)
        finally:
            _writing.reset(token)

    return call


def _watched_call[R](fn: Callable[[], R], path: Path) -> R:
    with watched(path):
        return fn()


async def look[R](fn: Callable[[], R], *, path: Path) -> R:
    """一次很快的查询. 超时抛 ``Stalled``; 写到一半时 (``writes``) 一直等, 只告警."""
    if _writing.get():
        return await asyncio.to_thread(_watched_call, fn, path)
    return await within(fn, path=path, patience=limit())


async def look_long[R](fn: Callable[[], R], *, path: Path) -> R:
    """费时长短不定的查询 (遍历、逐个核对), ``fn`` 里每一步调 ``beat``: 按有没有进展算超时.

    放下的线程和 ``within`` 记在同一处: 它返回以前, 同一个盘上的查询不再一次开一条.
    """
    if _writing.get():
        return await asyncio.to_thread(_watched_call, fn, path)

    key = _drive(path)
    _gate(key, path)
    returned = threading.Event()

    def run(_stop: threading.Event, step: Callable[[], None]) -> R:
        token = _step.set(step)
        try:
            return fn()
        finally:
            _step.reset(token)
            returned.set()

    try:
        result = await progressing(run, patience=limit(), path=path)
    except Stalled:
        _abandon(key, returned)
        raise
    _HELD_OFF.pop(key, None)
    return result
