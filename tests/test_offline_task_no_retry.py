"""(fork) 没连外网的活不进网络重试: 离线任务、没配 r18.dev 镜像的片商名同步."""

import pytest

from amane import task_outcome
from amane.db import Repository
from amane.db.models import TaskStatus, TaskType
from amane.handlers.protocol import TaskResult
from tests.test_failure_handling_wired import _run_once


@pytest.mark.asyncio(loop_scope="function")
async def test_offline_task_is_not_deferred_for_network(repo: Repository) -> None:
    task = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-001", "offline": True})
    assert task.id is not None
    saved = await _run_once(repo, TaskType.SCRAPE, TimeoutError(), task_id=task.id)
    assert saved.status is TaskStatus.FAILED


def test_unconfigured_mirror_is_a_skip_not_a_failure() -> None:
    result = TaskResult(True, result={"skipped": "r18_unavailable"})
    task_outcome.apply(TaskType.FACET_NAMES_SYNC, {}, result)
    assert result.success and result.retry is None and not result.warnings
