"""(fork, Q620) 页面上的「进行中」分清在跑和排着队被挡住."""

from typing import TYPE_CHECKING

from ...db import TaskStatus

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...app.runtime import AppRuntime
    from ...config import ConfigManager
    from ...db import Task


def queued_held(active: Sequence[Task], runtime: AppRuntime, config: ConfigManager) -> bool:
    """``active`` (排队或运行中的任务) 都在排队, 而且现在认领不了: 队列暂停, 或类型被挡住."""
    if not active or any(task.status == TaskStatus.RUNNING for task in active):
        return False
    return runtime.worker.is_paused or all(task.type in config.hot.worker.held_types for task in active)
