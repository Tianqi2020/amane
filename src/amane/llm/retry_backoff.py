"""(fork) 译文连续不合格时的退避 (R-25): 连续几次起, 下一个重译任务等 30 到 300 秒再出队.

进程内的计数, 重启清零. 影片简介由 worker 按任务结果记 (``scheduler/translation_hold.py``), 演员简介由处理器逐人记
(``actor_overview_backoff``); 任一个在等, worker 认领时就跳过两类重译任务 (问的是同一套模型).
"""

from __future__ import annotations

import time
from collections.abc import Callable

import structlog

from ..live_setting import live

logger = structlog.get_logger()

STREAK = 2
"""连续几次不合格起开始等."""
BASE_SECONDS = 30.0
MAX_SECONDS = 300.0


class RetryBackoff:
    """连续不合格的次数与等到什么时候 (单调时钟)."""

    def __init__(self, what: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._what = what
        self._clock = clock
        self.reset()

    def reset(self) -> None:
        self._streak = 0
        self._until = 0.0

    def record(self, ok: bool) -> None:
        if ok:
            self.reset()
            return
        self._streak += 1
        streak = live("llm.retry_hold_streak", STREAK)
        if self._streak < streak:
            return
        base = live("llm.retry_hold_base_seconds", BASE_SECONDS)
        longest = live("llm.retry_hold_max_seconds", MAX_SECONDS)
        seconds = min(longest, base * 2 ** min(self._streak - streak, 10))
        self._until = self._clock() + seconds
        logger.info(f"{self._what} translation retries held", consecutive=self._streak, seconds=seconds)

    def active(self) -> bool:
        return self._clock() < self._until


actor_overview_backoff = RetryBackoff("actor overview")
