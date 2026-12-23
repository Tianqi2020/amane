"""本机临时空间的名额: 一份原档开始下载之前先占够解压与打包要的地方, 免得全下完却没处解压."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_MARGIN = 1.05
"""恢复记录与压缩包头部多占的."""


def space_needed(size: int, *, unpacked: bool) -> int:
    """最多同时占多少: 旧包与解压出来的同时在, 或解压出来的与新包同时在. ``unpacked`` = 不用解压, 只有后一种."""
    return round(size * (1 + _MARGIN)) if unpacked else round(size * (1 + _MARGIN) * _MARGIN)


class Share:
    """占住的一份. 做完一步后调小, 腾出来的给别人."""

    def __init__(self, budget: SpaceBudget, size: int) -> None:
        self._budget = budget
        self.size = size

    def shrink(self, size: int) -> None:
        if size < self.size:
            self._budget.give_back(self.size - size)
            self.size = size


class SpaceBudget:
    """先来的先得; 排在前面的放不下时后面的也等, 大文件不会一直被小文件插队."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self._waiting: deque[tuple[int, asyncio.Future[None]]] = deque()

    def give_back(self, size: int) -> None:
        self.used -= size
        self._wake()

    def _wake(self) -> None:
        while self._waiting:
            size, future = self._waiting[0]
            if future.done():
                self._waiting.popleft()
                continue
            if self.used + size > self.limit:
                return
            self._waiting.popleft()
            self.used += size
            future.set_result(None)

    @asynccontextmanager
    async def reserve(self, size: int, *, first: bool = False) -> AsyncGenerator[Share]:
        """``first``: 用户点的, 排到别的前面."""
        if size > self.limit:
            raise ValueError("超过全部名额")
        future = asyncio.get_running_loop().create_future()
        self._waiting.insert(0 if first else len(self._waiting), (size, future))
        self._wake()
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.give_back(size)
            self._wake()
            raise
        share = Share(self, size)
        try:
            yield share
        finally:
            share.shrink(0)
