"""(fork) 「重做失败项」接口: 只重做没做成的部分, 只能点一次."""

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from amane.db.models import RESULT_REDO_KEY, TaskType


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_failed_items_queues_only_the_failed_part(client: AsyncClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    runtime.worker.retire()  # 只暂停的话, 已经在认领的那一次会把下面的任务拿走
    await runtime.worker.wait_stopped()
    task = await runtime.repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1})
    assert await runtime.repo.claim_next_task() is not None
    only = {"actor_id": 1, "only_sites": ["wikipedia"]}
    await runtime.repo.complete_task_with_followups(task.id, {RESULT_REDO_KEY: only}, [])

    response = await client.post(f"tasks/{task.id}/redo-failed")
    assert response.status_code == 202, response.text
    created = await runtime.repo.get_task(response.json()["id"])
    assert created is not None and created.id != task.id and created.payload == only
    assert (await client.post(f"tasks/{task.id}/redo-failed")).status_code == 409
