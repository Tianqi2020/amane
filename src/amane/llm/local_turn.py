"""(fork) 本机模型服务与转码轮流用显卡: 按「现在是不是真有请求」判断, 模型请求优先.

发往本机模型服务的请求都经 ``transport.py::llm_http_client`` 占一下 (``using``); 转码开工前 ``take``, 停下后 ``give_back``
(``transcode/gpu.py::GpuTurn``). 只看得见本进程发出的请求. 进程内的状态, 与 ``availability.translation_gate`` 同一性质.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

__all__ = ["LocalModelTurn", "local_model_turn"]

_WAIT_S = 30.0
"""请求最多等转码让出这么久, 到时照常发: 不能因为等显卡让翻译失败."""


class LocalModelTurn:
    def __init__(self, clock: Callable[[], float] = time.monotonic, wait_s: float = _WAIT_S) -> None:
        self._clock = clock
        self._wait_s = wait_s
        self._users = 0
        self._last_use: float | None = None
        self._freed: asyncio.Event | None = None
        """转码占着时非空, 归还时置位. 每次占用新建, 不跨事件循环沿用."""

    @property
    def users(self) -> int:
        """在途的请求数, 包括正在等的."""
        return self._users

    @property
    def taken(self) -> bool:
        return self._freed is not None

    @asynccontextmanager
    async def using(self) -> AsyncGenerator[None]:
        """包住发给本机模型服务的一次请求."""
        self._users += 1
        try:
            if (freed := self._freed) is not None:
                with suppress(TimeoutError):
                    async with asyncio.timeout(self._wait_s):
                        await freed.wait()
            yield
        finally:
            self._users -= 1
            self._last_use = self._clock()

    def wanted(self, quiet_s: float) -> bool:
        """有请求在途, 或离最后一次使用不到 ``quiet_s`` 秒."""
        if self._users:
            return True
        return self._last_use is not None and self._clock() - self._last_use < quiet_s

    def take(self) -> bool:
        """转码占用显卡. 有请求在途时返回假."""
        if self._users:
            return False
        if self._freed is None:
            self._freed = asyncio.Event()
        return True

    def give_back(self) -> None:
        """归还, 可重复调用."""
        freed, self._freed = self._freed, None
        if freed is not None:
            freed.set()


_TURN = LocalModelTurn()


def local_model_turn() -> LocalModelTurn:
    return _TURN
