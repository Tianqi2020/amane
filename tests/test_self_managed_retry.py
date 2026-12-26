"""(fork) 自己管退避的单站任务, 执行器不再叠一层网络重试."""

import asyncio
from contextlib import suppress

import pytest

from amane.db import Repository
from amane.db.models import TaskStatus, TaskType
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT


class _Offline(TaskHandler):
    payload_type = dict

    def __init__(self) -> None:
        pass

    async def handle(self, payload: dict) -> TaskResult:
        raise TimeoutError


@pytest.mark.parametrize("task_type", [TaskType.SCRAPE, TaskType.ACTOR_SCRAPE])
@pytest.mark.asyncio(loop_scope="function")
async def test_self_managed_task_is_not_retried_again(repo: Repository, task_type: TaskType) -> None:
    task = await repo.create_task(task_type, {"actor_id": 1, "number": "ABC-001", "own_retry": True})
    assert task.id is not None
    worker = AsyncWorker(repo, {task_type: _Offline()}, poll_interval=0.02)
    worker.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            await worker._done_queue.get()
    finally:
        worker.retire()
        await worker.wait_stopped()
        with suppress(Exception):
            await worker.drain()
    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.FAILED
