"""(fork) 简介译文连续不合格时的退避 (用户 2026-12-23 定): 等 30 到 300 秒再放下一个重译任务出队.

worker 用: 每个刮削任务结束后按结果里的 ``plot_outcome`` 记数. 连续 ``STREAK`` 次不合格起, 队尾的重译任务
(``ScrapePayload.translation_retry``) 暂缓认领, 每再不合格一次等的时间翻倍 (30、60、120、240、300 秒); 有一次合格就清零.
翻译后端在等条件 (服务没起 / 模型不在列表里) 时同样不放行, 免得白耗重译次数. 只挡重译任务, 别的任务照常出队.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import structlog

from ..handlers.models import PlotOutcome
from ..live_setting import live
from ..llm.availability import translation_gate

logger = structlog.get_logger()

STREAK = 3
"""连续几次不合格起开始等."""
BASE_SECONDS = 30.0
MAX_SECONDS = 300.0


class TranslationHold:
    """连续不合格的次数与等到什么时候 (单调时钟). 进程内, 重启清零."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._streak = 0
        self._until = 0.0

    def note(self, result: Mapping[str, Any] | None) -> None:
        """记一个刮削任务的结果; 没问过模型的不影响记数."""
        outcome = (result or {}).get("plot_outcome")
        if outcome is None:
            return
        if outcome == PlotOutcome.OK:
            self._streak, self._until = 0, 0.0
            return
        self._streak += 1
        streak = live("llm.retry_hold_streak", STREAK)
        if self._streak < streak:
            return
        base = live("llm.retry_hold_base_seconds", BASE_SECONDS)
        longest = live("llm.retry_hold_max_seconds", MAX_SECONDS)
        seconds = min(longest, base * 2 ** min(self._streak - streak, 10))
        self._until = self._clock() + seconds
        logger.info("plot translation retries held", consecutive=self._streak, seconds=seconds)

    def active(self) -> bool:
        return self._clock() < self._until or translation_gate().reason is not None
