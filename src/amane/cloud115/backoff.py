"""(fork) 后台搬运 / 换包循环遇到暂时错误 (连不上、超时) 先退避重试几次, 不一次就整体停下."""

from __future__ import annotations

import asyncio
from contextlib import suppress

from ..transient import network_reason
from .api import Unreachable

WAITS: tuple[float, ...] = (30.0, 120.0, 600.0)
"""连续第 n 次暂时错误后等多久; 用完还失败才停下."""


class Backoff:
    def __init__(self, waits: tuple[float, ...] = WAITS) -> None:
        self.waits = waits
        self.failures = 0

    def next_wait(self, exc: Exception) -> float | None:
        """这次失败值得再试时返回要等的秒数; 不是暂时错误或次数用完返回 ``None``."""
        if not (isinstance(exc, Unreachable) or network_reason(exc)) or self.failures >= len(self.waits):
            return None
        self.failures += 1
        return self.waits[self.failures - 1]

    def reset(self) -> None:
        self.failures = 0


async def pause(wake: asyncio.Event, seconds: float) -> None:
    """等满 ``seconds``, 用户有操作 (``wake``) 就提前醒."""
    wake.clear()
    with suppress(TimeoutError):
        await asyncio.wait_for(wake.wait(), seconds)
