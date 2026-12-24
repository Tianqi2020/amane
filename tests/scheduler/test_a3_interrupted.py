"""(fork) 被打断的整理任务只告警."""

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import Repository, TaskType
from amane.scheduler.interrupted import alert_interrupted_organize
from amane.scheduler.worker import REQUEUE_ON_SHUTDOWN, SHUTDOWN_ERROR


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupted_organize_is_alerted_and_not_requeued(repo: Repository) -> None:
    assert TaskType.ORGANIZE not in REQUEUE_ON_SHUTDOWN
    board = AlertBoard()
    failures.bind(board)
    try:
        task = await repo.create_task(TaskType.ORGANIZE, payload={"library_id": 1})
        other = await repo.create_task(TaskType.ORGANIZE, payload={"library_id": 2})
        assert task.id is not None and other.id is not None
        await repo.fail_task(task.id, error=SHUTDOWN_ERROR)
        await repo.fail_task(other.id, error="目标盘写不进")
        assert await alert_interrupted_organize(repo) == 1
        assert len(board.items()) == 1
    finally:
        failures.bind(None)
