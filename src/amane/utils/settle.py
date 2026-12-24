"""(fork) 放进线程池的写盘在任务被取消时停不下来: 等它做完再把取消抛出去, 库锁才不会在线程还在写时放掉."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any


async def settle[R](task: asyncio.Future[R], on_cancel: Callable[[], object] | None = None) -> R:
    """等 ``task`` 做完才返回或抛出取消. 再取消几次都一样接着等 (用户连点取消、随后关程序)."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = exc
            if on_cancel is not None:
                on_cancel()
    if cancelled is not None:
        if not task.cancelled():
            task.exception()  # 已按取消抛出, 标记异常取过
        raise cancelled
    return task.result()


async def settle_before_cancel[R](write: Coroutine[Any, Any, R]) -> R:
    return await settle(asyncio.ensure_future(write))
