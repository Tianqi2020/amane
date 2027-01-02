"""(fork) 主模型 / 英译模型轮流用, 不来回切换.

本机翻译服务一次只载一个模型 (``OLLAMA_MAX_LOADED_MODELS=1``): 日文与英文原文交替送来时, 每次换模型都要把另一个模型卸下、重新载入显存.
用户 2026-12-21 定: 先译日文, 英文的放到后面, 等日文译完再切到英译模型统一译. 规则:

- 主模型优先: 英译请求等主模型空下来 (没有在跑、也没有排队的主模型请求) 且已空了 ``idle_seconds`` 秒, 才切到英译模型;
  批量任务里日文请求一个接一个来, 中间的短暂空档不算译完.
- 切过去之后先把排着的英译请求做完, 主模型请求等它们 (在跑的与比它先来的) 都做完再切回; 比它后来的英译排到它后面,
  否则英译不断地来时主模型请求永远进不去.
- 等待发生在拿翻译器并发名额之前: 等着的请求不占名额, 不挡另一种模型的请求.

只有两种模型不同时才有切换 (``LLMTranslator`` 没设英译模型时不建本对象).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress

DEFAULT_IDLE_SECONDS = 30.0
"""主模型空了这么久才算日文译完、可以切到英译模型."""


class ModelSwitch:
    """主模型 (``primary=True``) 与英译模型 (``primary=False``) 的轮换闸门, 一个翻译器一个."""

    def __init__(self, idle_seconds: float = DEFAULT_IDLE_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._idle = idle_seconds
        self._clock = clock
        self._cond = asyncio.Condition()
        self._active: bool | None = None
        """现在载着哪个模型 (``True`` 主模型 / ``False`` 英译模型); 还没用过为 ``None``."""
        self._running = {True: 0, False: 0}
        self._tickets = itertools.count()
        self._waiting: dict[bool, set[int]] = {True: set(), False: set()}
        """排着的请求, 按到达先后编号."""
        self._primary_last = float("-inf")
        """主模型最近一次有请求在跑或排队的时刻."""

    @property
    def active(self) -> bool | None:
        return self._active

    def _primary_wait(self) -> float | None:
        """英译请求还要等多久 (秒); ``None`` 是主模型还没空下来 (要等通知)."""
        if self._running[True] or self._waiting[True]:
            return None
        return max(0.0, self._primary_last + self._idle - self._clock())

    def _earlier_waiting(self, primary: bool, ticket: int) -> bool:
        return any(other < ticket for other in self._waiting[primary])

    def _can_enter(self, primary: bool, ticket: int) -> bool:
        if self._active is None or self._active is primary:
            # 英译模型载着时主模型请求照样可以进 (下面的分支): 这里只看「同一种模型继续用」.
            if primary:
                return True
            if self._active is False:
                return not self._earlier_waiting(True, ticket)
            return self._primary_wait() == 0.0
        if primary:
            return not self._running[False] and not self._earlier_waiting(False, ticket)
        return self._primary_wait() == 0.0

    @asynccontextmanager
    async def use(self, primary: bool) -> AsyncGenerator[None]:
        async with self._cond:
            ticket = next(self._tickets)
            self._waiting[primary].add(ticket)
            if primary:
                self._primary_last = self._clock()
            try:
                while not self._can_enter(primary, ticket):
                    timeout = None if primary else self._primary_wait()
                    if timeout is None:
                        await self._cond.wait()
                    else:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(self._cond.wait(), timeout=max(timeout, 0.01))
            finally:
                self._waiting[primary].discard(ticket)
                self._cond.notify_all()  # 取消掉的主模型请求不能让后来的英译一直等下去
            self._active = primary
            self._running[primary] += 1
            self._cond.notify_all()  # 同一种模型的其余等待者不必等到各自超时
        try:
            yield
        finally:
            async with self._cond:
                self._running[primary] -= 1
                if primary:
                    self._primary_last = self._clock()
                self._cond.notify_all()
