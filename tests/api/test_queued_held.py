"""(fork, Q620) 排着队被挡住的任务不算「进行中」."""

from types import SimpleNamespace
from typing import Any

import pytest

from amane.api.support.queued_held import queued_held
from amane.db import TaskStatus
from amane.db.models import TaskType


@pytest.mark.parametrize(
    "task_type", [TaskType.CLOUD115_SCAN, TaskType.CLOUD115_APPLY, TaskType.FORUM_SEARCH, TaskType.JAVLIBRARY_SYNC]
)
@pytest.mark.parametrize(
    ("statuses", "paused", "held_type", "expected"),
    [
        ([], True, True, False),
        ([TaskStatus.QUEUED], False, False, False),
        ([TaskStatus.QUEUED], True, False, True),
        ([TaskStatus.QUEUED], False, True, True),
        ([TaskStatus.RUNNING], True, True, False),
        ([TaskStatus.QUEUED, TaskStatus.RUNNING], False, True, False),
    ],
)
def test_queued_held(
    task_type: TaskType, statuses: list[TaskStatus], paused: bool, held_type: bool, expected: bool
) -> None:
    tasks: Any = [SimpleNamespace(type=task_type, status=status) for status in statuses]
    runtime: Any = SimpleNamespace(worker=SimpleNamespace(is_paused=paused))
    config: Any = SimpleNamespace(
        hot=SimpleNamespace(worker=SimpleNamespace(held_types=[task_type] if held_type else []))
    )
    assert queued_held(tasks, runtime, config) is expected
