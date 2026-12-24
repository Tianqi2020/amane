"""执行可能一直不返回的同步函数: 网络盘没有响应时, 读文件的系统调用不返回, 结束 ffmpeg 后它也可能不退出.

线程池的线程卡住会占住名额, 并让程序退出时一直等它; 单独的守护线程可以放下不管.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["start_detached"]


def start_detached[R](fn: Callable[[], R]) -> asyncio.Future[R]:
    """在单独的守护线程里执行. 取消返回值只是不再等它, ``fn`` 照常执行到返回."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[R] = loop.create_future()

    def settle(result: R) -> None:
        if not future.done():
            future.set_result(result)

    def fail(error: Exception) -> None:
        if not future.done():
            future.set_exception(error)

    def work() -> None:
        try:
            result = fn()
        except Exception as exc:
            with suppress(RuntimeError):  # 事件循环已经关闭
                loop.call_soon_threadsafe(fail, exc)
        else:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, result)

    threading.Thread(target=work, daemon=True).start()
    return future
