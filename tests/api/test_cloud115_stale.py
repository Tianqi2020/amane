"""没记看过清单的老 115 整理任务重试回 409, 不排新任务; 批量里混着时只重试别的 (R-94)."""

import pytest
from httpx import AsyncClient

from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.usefixtures("stop_worker")]

OLD: dict[str, object] = {"kinds": ["junk"], "until_done": False, "archive_mode": "move"}
NEW: dict[str, object] = {**OLD, "seen": []}


async def _failed(repo: Repository, payload: dict[str, object]) -> int:
    """直接造一个失败的任务 (执行器已停, 结果固定)."""
    task = await repo.create_task(task_type=TaskType.CLOUD115_APPLY, payload=payload)
    assert task.id is not None
    await repo.fail_queued_tasks(error="没登录 115", task_ids=[task.id])
    current = await repo.get_task(task.id)
    assert current is not None and current.status == TaskStatus.FAILED
    return task.id


async def test_retrying_an_old_payload_is_refused(client: AsyncClient, repo: Repository) -> None:
    old, new = await _failed(repo, OLD), await _failed(repo, NEW)

    response = await client.post("tasks/batch", json={"action": "retry", "task_ids": [old]})
    assert response.status_code == 409 and "当前清单" in response.json()["detail"]
    assert len(await repo.find_tasks(task_types=[TaskType.CLOUD115_APPLY])) == 2

    response = await client.post("tasks/batch", json={"action": "retry", "task_ids": [old, new]})
    assert response.status_code == 200 and response.json()["submitted"] == 1
    assert response.json()["skipped_unreviewed"] == 1 and response.json()["skipped"] == 1
    [clone_id] = response.json()["task_ids"]
    clone = await repo.get_task(clone_id)
    assert clone is not None and clone.payload == NEW
