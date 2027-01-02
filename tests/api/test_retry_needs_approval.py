"""脚本重试会改片库或 115 的任务要用户同意 (Q430). 只从批量任务接口进."""

import pytest
from httpx2 import AsyncClient

from amane.api.human_only import REFUSAL
from amane.db.models import TaskType
from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", [TaskType.DISCARD, TaskType.TRANSCODE_REPLACE, TaskType.CLOUD115_APPLY])
async def test_a_script_cannot_retry_a_failed_task_that_changes_files(
    client: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType
) -> None:
    """(Q430) 丢弃、换片、115 整理的失败任务: 只报名字、不带原话的批量重试回 403, 一个也不排."""
    task = await repo.create_task(task_type, {"library_id": 1, "seen": []})
    assert task.id is not None
    await repo.fail_queued_tasks(error="boom", task_ids=[task.id])
    for name in ("Origin", "Cookie", "x-amane-ui-token"):  # 去掉界面身份
        client.headers.pop(name, None)

    body = {"action": "retry", "task_ids": [task.id]}
    resp = await client.post("tasks/batch", json=body, headers={"X-Amane-Operator": "sync-script"})

    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL, resp.text
    assert len(await repo.list_tasks()) == 1
