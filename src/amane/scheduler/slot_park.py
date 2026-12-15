"""(fork) 工作位软让位的登记表: worker 持有, 记录哪些任务让位中, 上限 ``max_parked`` (0 = 关, 同上游).

租约 / 监听 / 上下文绑定在 ``concurrency/slot_lease.py`` (中立模块); 机制说明见 ``docs/dev/task-system.md`` 「工作位软让位」.
收回**不阻塞**: 它发生在限速门里, 阻塞会卡住 javdb 唯一的并发; 占用数收回后可能暂时超出并发上限, 由 worker 不再认领新任务来消化.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.models import TaskType

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

TYPE_PARK_LIMITS: Mapping[TaskType, int] = {TaskType.ACTOR_SCRAPE: 2}
"""各类型同时让位的上限: 演员刮削 (javdb 排队) 最多 2 个, 不挤占影片刮削的让位名额 (台账 Q199)."""


class ParkRegistry:
    """让位中的任务集合. ``on_change`` 在集合变化时调用 (worker 借它唤醒主循环重新认领)."""

    def __init__(
        self,
        max_parked: int,
        on_change: Callable[[], None] | None = None,
        type_limits: Mapping[TaskType, int] | None = None,
    ) -> None:
        self.max_parked = max(0, max_parked)
        self._parked: set[int] = set()
        self._on_change = on_change
        self._type_limits = dict(TYPE_PARK_LIMITS if type_limits is None else type_limits)
        self._types: dict[int, TaskType] = {}

    @property
    def count(self) -> int:
        return len(self._parked)

    def is_parked(self, task_id: int) -> bool:
        return task_id in self._parked

    def track(self, task_id: int, task_type: TaskType) -> None:
        """登记任务类型 (有按类型的让位上限时用); 任务结束 ``release`` 一并清掉."""
        self._types[task_id] = task_type

    def park(self, task_id: int) -> bool:
        """让位; 已让位返回 ``True``, 达到上限返回 ``False``."""
        if task_id in self._parked:
            return True
        if len(self._parked) >= self.max_parked:
            return False
        task_type = self._types.get(task_id)
        limit = self._type_limits.get(task_type) if task_type is not None else None
        if limit is not None:
            limit = min(limit, self.max_parked - 1)  # 至少留一个位给别的类型 (影片刮削)
        if limit is not None and sum(1 for tid in self._parked if self._types.get(tid) is task_type) >= limit:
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

    def release(self, task_id: int) -> bool:
        """任务结束 (含取消 / 崩溃 / 关停): 收回并清掉类型登记, 保证登记不残留."""
        self._types.pop(task_id, None)
        return self.unpark(task_id)

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()
