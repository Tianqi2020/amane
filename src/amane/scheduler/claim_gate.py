"""(fork) 临时挡住 worker 认领新任务: 数据页清除会动任务正在用的东西时用; 和用户的「暂停」分开, 不改它.

worker 重建时新旧 worker 用同一个 (``app/runtime.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager


class ClaimGate:
    def __init__(self) -> None:
        self._holds = 0
        self.claiming = asyncio.Lock()
        """worker 认领一个任务并登记为执行中期间持有."""

    @property
    def held(self) -> bool:
        return self._holds > 0

    @asynccontextmanager
    async def hold(self) -> AsyncGenerator[None]:
        """进入时在途的认领已经做完并计入执行中的任务数; 退出之前不再认领."""
        self._holds += 1
        try:
            async with self.claiming:
                pass
            yield
        finally:
            self._holds -= 1
