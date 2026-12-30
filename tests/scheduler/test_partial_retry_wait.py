"""(fork) 要重做的网址还在再试间隔内: 自动重试排到到期之后并照常计次; 要等太久的不再排."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.db import TaskType
from amane.handlers.protocol import RetryPlan, TaskResult
from amane.scheduler.worker import AsyncWorker
from amane.transient import RETRY_DELAYS_S

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.parametrize(
    ("until", "expected"),
    [
        pytest.param(None, RETRY_DELAYS_S[0], id="没有退避"),
        pytest.param(-600, RETRY_DELAYS_S[0], id="已过期照原间隔"),
        pytest.param(30, RETRY_DELAYS_S[0], id="原间隔更晚"),
        pytest.param(3600, 3600, id="两小时内推到到期之后"),
        pytest.param(3 * 3600, None, id="超过两小时不再排"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_partial_retry_waits_for_the_backoff(
    repo: Repository, until: float | None, expected: float | None
) -> None:
    created = await repo.create_task(TaskType.SCRAPE, {"number": "PRW-001"})
    task = await repo.claim_next_task()
    assert task is not None and created.id == task.id and task.id is not None
    await repo.complete_task(task.id, {})
    now = time.time()
    plan = RetryPlan(
        "连不上", {"number": "PRW-001", "parts": ["images"]}, not_before=None if until is None else now + until
    )
    worker = cast("Any", SimpleNamespace(_repo=repo, _settle=lambda write: write()))
    result: TaskResult[Any] = TaskResult(success=True, retry=plan)

    again, tried = AsyncWorker._partial_retry(worker, task, result)

    assert tried == 0
    if expected is None:
        assert again is None
        return
    assert again is not None
    await AsyncWorker._queue_partial_retry(worker, task, again, tried)
    child = max(await repo.list_tasks(limit=10), key=lambda t: t.id or 0)
    state = (child.result or {})["_transient"]
    assert state["count"] == 1
    assert state["not_before"] == pytest.approx(now + expected, abs=5)
