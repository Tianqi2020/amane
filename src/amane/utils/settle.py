"""(fork) 放进线程池的写盘在任务被取消时停不下来: 等它做完再把取消抛出去, 库锁才不会在线程还在写时放掉."""

import asyncio
from collections.abc import Coroutine
from typing import Any


async def settle_before_cancel[R](write: Coroutine[Any, Any, R]) -> R:
    task = asyncio.ensure_future(write)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise
