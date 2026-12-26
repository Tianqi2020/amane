"""(fork) 线程之间多久可以换手 (解释器锁)."""

from __future__ import annotations

import sys

__all__ = ["quick_thread_switch"]

_SWITCH_S = 0.0005
"""sqlite 每读一行都要重新拿一次解释器锁, 有别的线程在计算时每行都要等这么久. 默认的 5 毫秒在 Windows 上会拉长到一个系统时钟周期
(约 16 毫秒), 任务多时读几万行要几十秒; 小于 1 毫秒才不受时钟周期限制. 代价: 等锁的线程会多占一些 CPU, 几个线程同时纯计算时总吞吐低两三成."""


def quick_thread_switch() -> None:
    """本进程启动时调用一次."""
    sys.setswitchinterval(_SWITCH_S)
