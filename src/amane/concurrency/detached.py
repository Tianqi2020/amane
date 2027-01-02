"""(fork) 执行可能一直不返回的磁盘操作: 网络盘没有响应时, 读写文件的系统调用不返回, 结束外部程序后它也可能不退出.

线程池的线程卡住会占住名额, 并让程序退出时一直等它; 单独的守护线程可以放下不管.
放下的线程照常执行到返回, 因此它之后能做的事须是无害的: 只读, 或只碰自己独占的文件.
(fork) 要写共享内容的线程, 锁交给它、结束才放开, 并登记在 ``LingeringWrites``.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["LingeringWrites", "SharedReads", "Stalled", "progressing", "start_detached", "within"]

logger = structlog.get_logger(__name__)

_CLOSE_WAIT_S = 3.0
"""关程序时最多等放下的写盘线程多久: 桌面壳只等 5 秒就强杀."""

_THERE_S = 30.0
"""看一眼文件最多等多久: 硬盘从休眠里转起来、网络盘重连都在这以内."""
_LEAVE_S = 5.0
"""让线程停下以后最多等它多久: 能读写时下一块就停, 再久就是卡在系统调用里."""
_LOOK_S = 0.2
_RETRY_S = 600.0
"""超时的读取一直不返回时, 过多久放一次新的读取去试这个盘."""
_MAX_STUCK = 5
"""同一个盘的不返回的线程到了这么多, 改成过 ``_RETRY_FULL_S`` 才放一次."""
_RETRY_FULL_S = 3600.0
_HARD_MAX = 50
"""同一个盘绝对最多留这么多: 按每小时一个是两天左右, 再多只是白占内存, 重启程序后重新计."""


class Stalled(Exception):
    """盘没有响应. 不是「文件不在」: 故意不继承 ``OSError``, 不会被当成读写出错."""

    def __init__(self, path: Path | None = None) -> None:
        super().__init__("盘没有响应, 稍后再试" + (f": {path}" if path is not None else ""))


class _GiveUp(Exception):
    """让放下的线程在下一次报进展时停下."""


_ABANDONED: dict[str, list[threading.Event]] = {}
"""盘 → 读取超时、还没返回的线程. 有这样的线程时一般不再对同一个盘开新的, 免得越积越多."""

_HELD_OFF: dict[str, float] = {}
"""盘 → 在此之前直接算没有响应; 读取有回应以后撤掉."""


def start_detached[R](fn: Callable[[], R]) -> asyncio.Future[R]:
    """在单独的守护线程里执行. 取消返回值只是不再等它, ``fn`` 照常执行到返回. 上下文变量与 ``to_thread`` 一样带过去."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[R] = loop.create_future()
    context = contextvars.copy_context()

    def settle(result: R) -> None:
        if not future.done():
            future.set_result(result)

    def fail(error: Exception) -> None:
        if not future.done():
            future.set_exception(error)

    def work() -> None:
        try:
            result = context.run(fn)
        except Exception as exc:
            with suppress(RuntimeError):  # 事件循环已经关闭
                loop.call_soon_threadsafe(fail, exc)
        else:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, result)

    threading.Thread(target=work, daemon=True).start()
    return future


class SharedReads:
    """同一个键同时只起一个读取线程: 等超时就放下, 下一次接着等它, 不再起新的.

    给费时长 (整个目录数一遍) 的只读操作: ``within`` 超时会把整个盘记成没有响应, 这里只算这一项.
    """

    def __init__(self) -> None:
        self._running: dict[str, asyncio.Future[Any]] = {}

    async def read[R](self, key: str, fn: Callable[[], R], *, timeout: float) -> R:
        """``timeout`` 秒没有返回抛 ``Stalled``; 线程照常执行到返回."""
        work = self._running.get(key)
        if work is None or work.done():
            work = self._running[key] = start_detached(fn)
            work.add_done_callback(_retrieve)
        if not (await asyncio.wait({work}, timeout=timeout))[0]:
            raise Stalled(Path(key))
        return work.result()


class LingeringWrites:
    """(fork) 请求可能先返回、还在写盘的守护线程.

    线程持有的东西 (库锁) 由它结束时交还; 关程序时置 ``closing`` 让它停在两个文件之间, 等一等, 停不下的记进日志.
    """

    def __init__(self) -> None:
        self.closing = threading.Event()
        self._open: dict[asyncio.Future[None], str] = {}

    def track(self, what: str, on_done: Callable[[], object]) -> Callable[[], None]:
        """登记一个写盘线程; 返回值由线程在结束时调用, ``on_done`` 随后在事件循环里执行."""
        loop = asyncio.get_running_loop()
        returned: asyncio.Future[None] = loop.create_future()
        self._open[returned] = what

        def finish() -> None:
            on_done()
            self._open.pop(returned, None)
            if not returned.done():
                returned.set_result(None)

        def done() -> None:
            with suppress(RuntimeError):  # 事件循环已经关闭
                loop.call_soon_threadsafe(finish)

        return done

    def busy(self, what: str) -> bool:
        return what in self._open.values()

    async def aclose(self, wait: float = _CLOSE_WAIT_S) -> None:
        self.closing.set()
        if self._open:
            await asyncio.wait(set(self._open), timeout=wait)
        if self._open:
            logger.warning("writes unfinished at shutdown", paths=list(self._open.values()))


def _retrieve(work: asyncio.Future[Any]) -> None:
    if not work.cancelled():
        work.exception()  # 取走: 可能已经没有人在等


def _drive(path: Path) -> str:
    """路径在哪个盘或共享上; 只有根目录可认时 (POSIX) 按所在文件夹分."""
    return path.anchor if len(path.anchor) > 1 else str(path.parent)


def _wait_for(stuck: int) -> float:
    return _RETRY_S if stuck < _MAX_STUCK else _RETRY_FULL_S


def _gate(key: str, path: Path) -> None:
    """(fork) 开新的读取前问一下这个盘: 超时的读取还没返回时抛 ``Stalled``, 过了等待期放这一次."""
    if waiting := [event for event in _ABANDONED.get(key, ()) if not event.is_set()]:
        _ABANDONED[key] = waiting
        now = time.monotonic()
        if len(waiting) >= _HARD_MAX or now < _HELD_OFF.get(key, 0.0):
            raise Stalled(path)
        if key in _HELD_OFF:
            _HELD_OFF[key] = now + _wait_for(len(waiting))  # 这一次放行; 它返回以前别的照样直接抛


def _abandon(key: str, returned: threading.Event) -> None:
    """(fork) 记下放下的读取线程 (返回时它自己置 ``returned``), 并开始等待期."""
    _ABANDONED.setdefault(key, []).append(returned)
    _HELD_OFF[key] = time.monotonic() + _wait_for(len(_ABANDONED[key]))


async def within[R](fn: Callable[[], R], *, path: Path, patience: float | None = None) -> R:
    """只读地看一下 ``path``. ``patience`` 秒没有返回抛 ``Stalled``.

    同一个盘上超时的读取还没返回时直接抛, 过一阵放一次新的去试: 那一个调用可能永远不返回, 而盘早已恢复.
    """
    key = _drive(path)
    _gate(key, path)
    returned = threading.Event()

    def look() -> R:
        try:
            return fn()
        finally:
            returned.set()

    work = start_detached(look)
    try:
        if not (await asyncio.wait({work}, timeout=_THERE_S if patience is None else patience))[0]:
            _abandon(key, returned)
            raise Stalled(path)
        _HELD_OFF.pop(key, None)
        return work.result()
    finally:
        work.cancel()


async def progressing[R](
    fn: Callable[[threading.Event, Callable[[], None]], R],
    *,
    patience: float | None,
    leave: float | None = None,
    path: Path | None = None,
) -> R:
    """费时长短不定的读写: 按有没有进展判断, 不限总时长. ``fn(stop, step)`` 每有进展调一次 ``step``.

    ``patience`` 秒没有进展抛 ``Stalled``; ``None`` = 一直等. 超时或取消时置 ``stop`` (此后 ``step`` 抛异常),
    最多再等 ``leave`` 秒让线程停下, 停不下就放下它.
    """
    leave = _LEAVE_S if leave is None else leave
    stop = threading.Event()
    steps = 0

    def step() -> None:
        nonlocal steps
        if stop.is_set():
            raise _GiveUp
        steps += 1

    work = start_detached(partial(fn, stop, step))
    try:
        seen, quiet, look = -1, 0.0, _LOOK_S if patience is None else min(_LOOK_S, patience)
        while not (await asyncio.wait({work}, timeout=look))[0]:
            # 按检查的次数累计, 不看钟: 电脑睡眠的时间不算.
            seen, quiet = steps, quiet + look if steps == seen else 0.0
            if patience is not None and quiet >= patience:
                stop.set()
                await asyncio.wait({work}, timeout=leave)
                if work.done() and work.exception() is None:
                    break
                raise Stalled(path)
        return work.result()
    except asyncio.CancelledError:
        stop.set()
        await asyncio.wait({work}, timeout=leave)
        raise
    finally:
        if work.done() and not work.cancelled():
            work.exception()  # 取走, 免得报「没有人接的异常」
        else:
            work.cancel()
