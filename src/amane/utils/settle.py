"""(fork) 放进线程池的写盘在任务被取消时停不下来: 等它做完再把取消抛出去, 库锁才不会在线程还在写时放掉."""

import asyncio
import sys
import threading
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import structlog

from .threads import in_thread

logger = structlog.get_logger(__name__)

_SLOW_AFTER_S = 3.0  # 桌面壳退出时只等 5 秒就强杀, 要赶在那之前记下
_stops: ContextVar[tuple[threading.Event, ...]] = ContextVar("write_stops", default=())  # 由外到内


def stop_requested() -> bool:
    """``write_in_thread`` 的线程里问: 调用方是不是已经取消. 分批做的写盘做完手上这一批就停."""
    return any(event.is_set() for event in _stops.get())


def _caller() -> str:
    """本文件以外最近的调用处, 日志里认得出在等谁."""
    frame = sys._getframe(1)
    while frame is not None and frame.f_globals is globals():
        frame = frame.f_back
    if frame is None:
        return "?"
    return f"{frame.f_code.co_qualname} ({Path(frame.f_code.co_filename).name}:{frame.f_lineno})"


async def settle[R](
    task: asyncio.Future[R], on_cancel: Callable[[], object] | None = None, *, what: str | None = None
) -> R:
    """等 ``task`` 做完才返回或抛出取消. 再取消几次都一样接着等 (用户连点取消、随后关程序).

    取消后过 ``_SLOW_AFTER_S`` 秒还没做完记一条警告 (网络盘卡死时看得出卡在哪), 照样接着等."""
    cancelled: asyncio.CancelledError | None = None
    loop = asyncio.get_running_loop()
    warn_at: float | None = None
    warned = False
    while not task.done():
        timeout = None if warn_at is None or warned else max(warn_at - loop.time(), 0)
        try:
            await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError as exc:
            cancelled = exc
            if warn_at is None:
                warn_at = loop.time() + _SLOW_AFTER_S
            if on_cancel is not None:
                on_cancel()
        if warn_at is not None and not warned and not task.done() and loop.time() >= warn_at:
            warned = True
            logger.warning("cancelled but still waiting for a write to finish", what=what, at=_caller())
    if cancelled is not None:
        if not task.cancelled() and (failed := task.exception()) is not None:
            # (fork, Q610) 按取消抛出, 这里不记就再没有地方看得到了
            logger.warning("write failed after cancel", what=what, at=_caller(), exc_info=failed)
        raise cancelled
    return task.result()


async def settle_before_cancel[R](write: Coroutine[Any, Any, R], *, what: str | None = None) -> R:
    stop = threading.Event()
    token = _stops.set((*_stops.get(), stop))  # 下面建的任务与线程带着这份上下文
    try:
        return await settle(asyncio.ensure_future(write), stop.set, what=what)
    finally:
        _stops.reset(token)


async def finish_despite_cancel[R](write: Coroutine[Any, Any, R], on_dropped: Callable[[], object] | None = None) -> R:
    """(fork, Q610) 不可打断的最后一段: 这期间来的取消等它做完后作罢 —— 做成了就照常返回结果 (任务按完成记, 不报「已取消」).

    不置 ``stop_requested``: 这一段必须整段做完. 做失败时照 ``settle`` 抛取消.
    作罢时记一行日志并调 ``on_dropped``, 让调用方告诉用户取消来晚了."""
    task = asyncio.ensure_future(write)
    try:
        return await settle(task)
    except asyncio.CancelledError:
        if not task.done() or task.cancelled() or task.exception() is not None:
            raise
        current = asyncio.current_task()
        while current is not None and current.cancelling():
            current.uncancel()
        logger.info("cancel came too late, the last step was already done", at=_caller())
        if on_dropped is not None:
            on_dropped()
        return task.result()


class write_in_thread[**P, R](in_thread[P, R]):
    """写盘用的 ``in_thread``: 调用方被取消时等线程做完才抛取消."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]:
        what = getattr(self.sync, "__qualname__", None)
        return settle_before_cancel(asyncio.to_thread(self.sync, *args, **kwargs), what=what)
