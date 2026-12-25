"""(fork) 自动重试排上后父任务不再给「重做失败项」; 改判全失败时后继任务照建."""

import pytest

from amane.db import Repository
from amane.db.models import RESULT_REDO_KEY, TaskStatus, TaskType
from amane.handlers.protocol import FollowupTask, RetryPlan, TaskResult
from tests.test_failure_handling_wired import _run_once, _Upscaled


@pytest.mark.asyncio(loop_scope="function")
async def test_parent_drops_redo_once_a_retry_is_queued(repo: Repository) -> None:
    plan = RetryPlan("来源连不上", {"actor_id": 2}, 1)
    saved = await _run_once(repo, TaskType.NFO_FIELD_SYNC, TaskResult(True, result={"patched": 1}, retry=plan))
    assert saved.status is TaskStatus.DONE
    assert RESULT_REDO_KEY not in (saved.result or {})
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_followups_survive_a_total_failure(repo: Repository) -> None:
    after = FollowupTask(key="after", task_type=TaskType.CLEANUP, payload={}, priority=0)
    outcome = TaskResult(True, result=_Upscaled(), followups=[after])
    saved = await _run_once(repo, TaskType.UPSCALE, outcome)
    assert saved.status is TaskStatus.FAILED
    assert len(await repo.list_tasks(task_types=[TaskType.CLEANUP])) == 1
