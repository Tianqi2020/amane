"""(fork) 会话级的限速桶: 各桶的限速器与并发名额跨设置重建保留 (挂在 ``ExitHealth.extra`` 上).

保存设置会重建网络栈, 旧 worker 里没做完的任务继续用旧的那一套 (让位等限速的任务可能有上百个, 要等很久才排空). 限速器各建一份的话,
新旧两套同时按各自的间隔发请求, 同一个账号 / IP 的实际频率翻倍, 而且新的一份不知道上一次请求是什么时候发的. 这里同一个桶只有一份:
重建时按新设置就地改间隔与名额, 新旧两套共用.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..concurrency.priority import PrioritySemaphore
from .http import SpacedLimiter

if TYPE_CHECKING:
    import random

LIMITER_BOOK_KEY = "limiter_book"
SITE_WIDE = ""
"""桶的出口一栏: 整站一份 (不分出口)."""

type BucketKey = tuple[str, str]
"""``(host, 出口组)``; 整站一份的出口组是 ``SITE_WIDE``."""


class LimiterBook:
    """``generation`` 是哪一次重建: 旧的网络栈还在用的时候, 它的旧设置不能盖掉新设置 (同一个桶只认最新一次重建给的值)."""

    def __init__(self) -> None:
        self._limiters: dict[BucketKey, tuple[int, SpacedLimiter]] = {}
        self._seats: dict[BucketKey, tuple[int, int, PrioritySemaphore]] = {}
        self._generation = 0

    def next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def limiter(
        self,
        key: BucketKey,
        rate: float,
        jitter: float = 0.0,
        *,
        generation: int,
        rng: random.Random | None = None,
    ) -> SpacedLimiter:
        found = self._limiters.get(key)
        if found is None:
            limiter = SpacedLimiter(rate, jitter, rng=rng)
        else:
            known, limiter = found
            if generation < known:
                return limiter
            limiter.configure(rate, jitter)
        self._limiters[key] = (generation, limiter)
        return limiter

    def seats(self, key: BucketKey, limit: int, *, generation: int) -> PrioritySemaphore:
        """同时在途的名额; 上限变了就地增减 (减少时不打断已经在途的)."""
        found = self._seats.get(key)
        if found is None:
            semaphore = PrioritySemaphore(limit)
        else:
            known, old, semaphore = found
            if generation < known:
                return semaphore
            if old != limit:
                semaphore.add_seats(limit - old)
        self._seats[key] = (generation, limit, semaphore)
        return semaphore
