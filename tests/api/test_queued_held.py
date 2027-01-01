"""(fork, Q620) 排着队被挡住的任务不算「进行中」."""

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from amane.api.support.queued_held import queued_held
from amane.db import TaskStatus
from amane.db.models import TaskType

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository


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


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_undo_and_cleanup_scan_are_reported_as_held(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """(fork) 撤回与失效记录扫描排着队被挡住时, 页面拿到的是「被挡住」而不只是「进行中」."""
    root = tmp_path / "lib"
    root.mkdir()
    created = await client.post("libraries", json={"path": str(root), "scan": False})
    assert created.status_code == 201, created.text
    library_id = created.json()["id"]
    held = [TaskType.TEST_MODE_UNDO.value, TaskType.SCAN_INVALID.value]
    assert (await client.patch("config", json={"worker": {"held_types": held}})).status_code == 200
    await repo.create_task(TaskType.TEST_MODE_UNDO, {})
    await repo.create_task(TaskType.SCAN_INVALID, {"library_id": library_id})

    status = (await client.get("test-mode")).json()
    inventory = (await client.get(f"libraries/{library_id}/cleanup/inventory")).json()

    assert status["undo_running"] and status["undo_held"]
    assert inventory["scan_running"] and inventory["scan_held"]
