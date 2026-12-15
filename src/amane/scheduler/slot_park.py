"""(fork) 工作位软让位: 任务在等限速排队时不占 worker 的工作位.

刮削第三段里的取回 (javdb 每部要等十几秒到几分钟的限速) 大部分时间都在排队, 却一直占着一个工作位, 别的任务排不上.
任务的取回全部在 ``QueueClock`` 排队 (``crawlers/queue_clock.py``) 持续 ``PARK_AFTER_SECONDS`` 秒, 就「让位」: 任务仍是
RUNNING, 但 worker 的并发计数里不再算它, 可以多认领一个; 有一个取回开始真正发请求 / 取回结束 / 第三段结束就立刻「收回」.

- 收回**不阻塞**: 它发生在限速门 (``limiters.slot(host)``) 里, 阻塞会卡住 javdb 唯一的并发. 收回后占用数可能暂时超出并发上限,
  由 worker 不再认领新任务来消化.
- ``ParkRegistry``: worker 持有, 记录哪些任务让位中, 上限 ``max_parked`` (0 = 关, 同上游).
- ``SlotLease``: 一个任务的租约, 幂等; worker 用 ``bind_lease`` 绑进任务的上下文, 引擎经 ``current_lease`` 取用.
- ``ParkWhenQueued``: 监听一组取回的 ``QueueClock``, 按上面的规则让位 / 收回; 没有租约时什么都不做.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ..observability import current

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from ..crawlers.queue_clock import QueueClock

PARK_AFTER_SECONDS = 3.0
"""全部在途取回都在排队满这么久才让位 (短暂排队不让位, 免得来回切换)."""


class ParkRegistry:
    """让位中的任务集合. ``on_change`` 在集合变化时调用 (worker 借它唤醒主循环重新认领)."""

    def __init__(self, max_parked: int, on_change: Callable[[], None] | None = None) -> None:
        self.max_parked = max(0, max_parked)
        self._parked: set[int] = set()
        self._on_change = on_change

    @property
    def count(self) -> int:
        return len(self._parked)

    def is_parked(self, task_id: int) -> bool:
        return task_id in self._parked

    def park(self, task_id: int) -> bool:
        """让位; 已让位返回 ``True``, 达到上限返回 ``False``."""
        if task_id in self._parked:
            return True
        if len(self._parked) >= self.max_parked:
            return False
        self._parked.add(task_id)
        self._changed()
        return True

    def unpark(self, task_id: int) -> bool:
        """收回 (不阻塞); 返回之前是否让位中."""
        if task_id not in self._parked:
            return False
        self._parked.discard(task_id)
        self._changed()
        return True

    release = unpark
    """任务结束 (含取消 / 崩溃 / 关停): 等同收回, 保证登记不残留."""

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()


class SlotLease:
    """一个任务的让位租约; ``park`` / ``unpark`` 幂等."""

    def __init__(self, task_id: int, registry: ParkRegistry) -> None:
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
