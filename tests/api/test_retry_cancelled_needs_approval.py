"""脚本按号重试已取消的受限任务同样要用户同意 (Q614). 只从批量任务接口进."""

import pytest
from httpx2 import AsyncClient

from amane.api.human_only import REFUSAL
from amane.db.models import TASK_CANCEL_ERROR, TaskType
from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", [TaskType.ORGANIZE, TaskType.DELETE, TaskType.LEGACY_CLEANUP])
async def test_a_script_cannot_retry_a_cancelled_guarded_task(
    client: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType
) -> None:
    """(Q614) 已取消的整理 / 删除 / 清理旧版产物任务: 不带原话的批量重试回 403, 一个也不排."""
    task = await repo.create_task(task_type, {"library_id": 1})
    assert task.id is not None
    await repo.fail_queued_tasks(error=TASK_CANCEL_ERROR, task_ids=[task.id])
    for name in ("Origin", "Cookie", "x-amane-ui-token"):  # 去掉界面身份
        client.headers.pop(name, None)

    body = {"action": "retry", "task_ids": [task.id]}
    resp = await client.post("tasks/batch", json=body, headers={"X-Amane-Operator": "sync-script"})

    assert resp.status_code == 403 and resp.json()["detail"] == REFUSAL, resp.text
    assert len(await repo.list_tasks()) == 1
