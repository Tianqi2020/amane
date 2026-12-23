"""同时传输的名额. 用户发起的传输先得到名额, 弃置的包其次, 后台重新打包只使用剩下的."""

from __future__ import annotations

import asyncio
import heapq
import itertools
from contextlib import asynccontextmanager
from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


class Lane(IntEnum):
    """值小的先得到名额."""

    USER = 0
    PACKS = 1
    """弃置的包上传."""
    BACKGROUND = 2


class Slots:
    """``limit`` 是全部传输的名额, ``background_limit`` 是其中后台最多能占的 (别的任务在跑时调低).

    调低之后不打断正在传的, 等它们各自释放名额.
    """

    def __init__(self, limit: int, *, background_limit: int | None = None) -> None:
        self._limit = 0
        self._background_limit = 0
        self._used = dict.fromkeys(Lane, 0)
        self._waiting: list[tuple[int, int, asyncio.Future[None]]] = []
        self._order = itertools.count()
        self.resize(limit, background_limit=background_limit)

    @property
    def used(self) -> int:
        return sum(self._used.values())

    def resize(self, limit: int, *, background_limit: int | None = None) -> None:
        if limit < 1:
            raise ValueError("名额至少为 1")
        self._limit = limit
        self._background_limit = limit if background_limit is None else max(0, min(background_limit, limit))
        self._wake()

    def _free(self, lane: Lane) -> bool:
        if self.used >= self._limit:
            return False
        return lane is not Lane.BACKGROUND or self._used[lane] < self._background_limit

    def _wake(self) -> None:
        kept: list[tuple[int, int, asyncio.Future[None]]] = []
        while self._waiting:
            lane, order, future = heapq.heappop(self._waiting)
            if future.done():
                continue
            if self._free(Lane(lane)):
                self._used[Lane(lane)] += 1
                future.set_result(None)
            else:
                kept.append((lane, order, future))
        self._waiting = kept
        heapq.heapify(self._waiting)

    @asynccontextmanager
    async def take(self, lane: Lane) -> AsyncGenerator[None]:
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (lane, next(self._order), future))
        self._wake()
        try:
            await future
        except asyncio.CancelledError:
            # 取消与得到名额可能发生在同一轮: 已经得到的要还回去
            if future.done() and not future.cancelled():
                self._release(lane)
            raise
        try:
            yield
        finally:
            self._release(lane)

    def _release(self, lane: Lane) -> None:
        self._used[lane] -= 1
        self._wake()
