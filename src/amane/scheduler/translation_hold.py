"""(fork) 简介译文连续不合格时的退避 (用户 2026-12-23 定): 等 30 到 300 秒再放下一个重译任务出队.

worker 用: 每个刮削任务结束后按结果里的 ``plot_outcome`` 记数 (规则见 ``llm/retry_backoff.py``, 演员简介的记数也在那里).
翻译后端在等条件 (服务没起 / 模型不在列表里) 时同样不放行, 免得白耗重译次数. 只挡重译任务, 别的任务照常出队.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from ..handlers.models import PlotOutcome
from ..llm.availability import translation_gate
from ..llm.retry_backoff import STREAK, RetryBackoff, actor_overview_backoff

__all__ = ["STREAK", "TranslationHold"]


class TranslationHold:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._plot = RetryBackoff("plot", clock)

    def note(self, result: Mapping[str, Any] | None) -> None:
        """记一个刮削任务的结果; 没问过模型的不影响记数."""
        outcome = (result or {}).get("plot_outcome")
        if outcome is not None:
            self._plot.record(outcome == PlotOutcome.OK)

    def active(self) -> bool:
        return self._plot.active() or actor_overview_backoff.active() or translation_gate().reason is not None
