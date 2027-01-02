"""(fork) 工作位软让位的租约 (中立模块: scheduler 从这里导入, 不依赖 aggregate).

任务的请求全在限速门前排队满 ``net_activity.PARK_AFTER_SECONDS`` 秒就「让位」 (``SlotLease.park``): 任务仍是 RUNNING, 但 worker 的并发计数里
不再算它; 有请求开始发送、或不再有请求排队就立刻收回 (不阻塞). 何时让位 / 收回由 ``concurrency/net_activity.NetActivity`` 判定 (worker 把它的
回调接到这里的 ``park`` / ``unpark``), 登记表与并发判断在 ``scheduler/slot_park.py`` (``ParkRegistry``).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Protocol

from ..observability import current

if TYPE_CHECKING:
    from collections.abc import Callable


class LeaseRegistry(Protocol):
    """租约需要的登记表接口 (``scheduler.slot_park.ParkRegistry`` 实现它)."""

    @property
    def count(self) -> int: ...
    def park(self, task_id: int) -> bool: ...
    def unpark(self, task_id: int) -> bool: ...


class SlotLease:
    """一个任务的让位租约; ``park`` / ``unpark`` 幂等."""

    def __init__(self, task_id: int, registry: LeaseRegistry, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.task_id = task_id
        self._registry = registry
        self.parked = False
        self._clock = clock
        self._parked_at = 0.0
        self._parked_total = 0.0

    @property
    def queued_s(self) -> float:
        """让位的累计秒数 (含还没收回的这一段)."""
        return self._parked_total + (self._clock() - self._parked_at if self.parked else 0.0)

    def park(self) -> bool:
        if self.parked:
            return True
        if not self._registry.park(self.task_id):
            return False
        self.parked = True
        self._parked_at = self._clock()
        # (fork, Q492) 进出很频繁, 只在 DEBUG 记; 一个任务让位的累计秒数写在它结束那一条里
        current().debug("task slot parked", task_id=self.task_id, parked=self._registry.count)
        return True

    def unpark(self) -> None:
        if not self.parked:
            return
        self._parked_total += self._clock() - self._parked_at
        self.parked = False
        self._registry.unpark(self.task_id)
        current().debug("task slot resumed", task_id=self.task_id, parked=self._registry.count)
