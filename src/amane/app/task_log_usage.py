"""(fork) 数据管理页: 已结束任务的日志目录数过一次就记住大小, 只放内存, 重启后重数.

放在 ``data_usage`` 包外面: ``runtime.py`` 要在导入期用到它, 导入那个包会连带导入清除逻辑.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

type TaskLogKey = tuple[datetime | None, int]
"""(任务的 ``finished_at``, 目录的修改时间 ns): 任一变了就重数. 没有数据库记录的目录前一项为空."""


class TaskLogUsageCache:
    """按任务 id 记 (字节数, 文件数); 扫描在工作线程里读写."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._known: dict[int, tuple[TaskLogKey, int, int]] = {}
        self._generation = 0

    @property
    def generation(self) -> int:
        """开数之前取一次交给 ``put``: 期间清除过就不记 (可能数到了删一半的目录)."""
        with self._lock:
            return self._generation

    def get(self, task_id: int, key: TaskLogKey) -> tuple[int, int] | None:
        with self._lock:
            known = self._known.get(task_id)
        if known is None or known[0] != key:
            return None
        return known[1], known[2]

    def put(self, task_id: int, key: TaskLogKey, size: int, files: int, *, generation: int) -> None:
        with self._lock:
            if generation == self._generation:
                self._known[task_id] = (key, size, files)

    def retain(self, task_ids: Iterable[int]) -> None:
        """只留盘上还在的目录, 不让记录一直涨."""
        keep = set(task_ids)
        with self._lock:
            for task_id in self._known.keys() - keep:
                del self._known[task_id]

    def forget(self, task_ids: Iterable[int]) -> None:
        with self._lock:
            self._generation += 1
            for task_id in task_ids:
                self._known.pop(task_id, None)

    def __contains__(self, task_id: int) -> bool:
        with self._lock:
            return task_id in self._known
