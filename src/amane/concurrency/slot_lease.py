"""(fork) 工作位软让位的租约与监听 (中立模块: scheduler 与 aggregate 都从这里导入, 不互相依赖).

任务的取回全部在 ``QueueClock`` 排队满 ``PARK_AFTER_SECONDS`` 秒就「让位」 (``SlotLease.park``): 任务仍是 RUNNING, 但 worker 的并发计数里不再算它;
有取回开始真正发请求 / 取回结束 / 这一轮结束就立刻收回 (不阻塞). 登记表与并发判断在 ``scheduler/slot_park.py`` (``ParkRegistry``).

- ``SlotLease``: 一个任务的租约, 幂等; worker 用 ``bind_lease`` 绑进任务的上下文, 引擎经 ``current_lease`` 取用.
- ``ParkWhenQueued``: 监听一组取回的 ``QueueClock``, 按上面的规则让位 / 收回; 没有租约时什么都不做.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol

from ..observability import current

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from ..crawlers.queue_clock import QueueClock


class LeaseRegistry(Protocol):
    """租约需要的登记表接口 (``scheduler.slot_park.ParkRegistry`` 实现它)."""

    @property
    def count(self) -> int: ...
    def park(self, task_id: int) -> bool: ...
    def unpark(self, task_id: int) -> bool: ...


PARK_AFTER_SECONDS = 3.0
"""全部在途取回都在排队满这么久才让位 (短暂排队不让位, 免得来回切换)."""


class SlotLease:
    """一个任务的让位租约; ``park`` / ``unpark`` 幂等."""

    def __init__(self, task_id: int, registry: LeaseRegistry) -> None:
        self.task_id = task_id
        self._registry = registry
        self.parked = False

    def park(self) -> bool:
        if self.parked:
            return True
        if not self._registry.park(self.task_id):
            return False
        self.parked = True
        current().info("task slot parked", task_id=self.task_id, parked=self._registry.count)
        return True

    def unpark(self) -> None:
        if not self.parked:
            return
        self.parked = False
        self._registry.unpark(self.task_id)
        current().info("task slot resumed", task_id=self.task_id, parked=self._registry.count)


_LEASE: ContextVar[SlotLease | None] = ContextVar("amane_slot_lease", default=None)


def current_lease() -> SlotLease | None:
    return _LEASE.get()


@contextmanager
def bind_lease(lease: SlotLease | None) -> Generator[SlotLease | None]:
    """块内 (含其中创建的任务) ``current_lease()`` 取到 ``lease``."""
    token = _LEASE.set(lease)
    try:
        yield lease
    finally:
        _LEASE.reset(token)


class ParkWhenQueued:
    """监听一组取回的 ``QueueClock``: 全部在途都在排队满 ``park_after`` 秒才让位, 任一结束排队 / ``done(key)`` 立即收回, ``close()`` 必收回.

    没有租约 (``lease is None``, worker 没开让位或不在 worker 里) 时什么都不做.
    """

    def __init__(
        self,
        clocks: Mapping[str, QueueClock],
        lease: SlotLease | None = None,
        *,
        park_after: float | None = None,
    ) -> None:
        self._clocks = dict(clocks)
        self._pending = set(self._clocks)
        self._lease = lease if lease is not None else current_lease()
        self._park_after = PARK_AFTER_SECONDS if park_after is None else park_after
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False
        if self._lease is None:
            self._closed = True
            return
        for clock in self._clocks.values():
            clock.listener = self._changed
        self._changed()

    def _all_queueing(self) -> bool:
        return bool(self._pending) and all(self._clocks[key].queueing for key in self._pending)

    def _changed(self, _clock: QueueClock | None = None) -> None:
        if self._closed or self._lease is None:
            return
        if self._all_queueing():
            if self._timer is None and not self._lease.parked:
                self._timer = asyncio.get_running_loop().call_later(self._park_after, self._fire)
        else:
            self._cancel_timer()
            self._lease.unpark()

    def _fire(self) -> None:
        self._timer = None
        if not self._closed and self._lease is not None and self._all_queueing() and not self._lease.park():
            # 让位已达上限: 过一阵再试 (别的任务收回后名额会空出来), 期间一直排队就不会有别的事件提醒它.
            self._timer = asyncio.get_running_loop().call_later(self._park_after, self._fire)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def done(self, key: str) -> None:
        """这个取回结束 (完成 / 超时 / 取消): 不再计入, 剩下的都在排队才可能继续让位."""
        if key in self._pending:
            self._pending.discard(key)
            clock = self._clocks.get(key)
            if clock is not None:
                clock.listener = None
            self._changed()

    def close(self) -> None:
        """第三段 (这一轮) 结束: 取消计时、收回名额."""
        if self._lease is None:
            return
        self._closed = True
        self._cancel_timer()
        for clock in self._clocks.values():
            clock.listener = None
        self._lease.unpark()
