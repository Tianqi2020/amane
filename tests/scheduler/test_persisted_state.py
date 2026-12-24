"""(fork) 暂停状态与后台重试次数重启后不丢; 任务结果的通用警告字段."""

from typing import TYPE_CHECKING

import pytest

from amane.api.models.tasks import TaskResponse
from amane.db.models import TaskType
from amane.handlers.protocol import TaskResult
from amane.scheduler import pause_state
from amane.scheduler.retry_counts import RetryCounts, RetryState
from amane.task_warnings import TaskWarning, from_result
from amane.utils.model import to_resp

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


def test_pause_survives_restart(tmp_path: Path) -> None:
    assert pause_state.load(tmp_path) is None
    first = pause_state.save(tmp_path, "user")
    assert pause_state.save(tmp_path, "system") == first  # 保留最早那次
    assert pause_state.load(tmp_path) == first
    pause_state.clear(tmp_path)
    assert pause_state.load(tmp_path) is None
    (tmp_path / pause_state.FILE_NAME).write_text("{坏", "utf-8")
    broken = pause_state.load(tmp_path)
    assert broken is not None and broken.by == "system"  # 读不懂按暂停着处理


def test_retry_counts_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "retry_counts.json"
    RetryCounts(path).set("dedup:tag", RetryState(3, 100.0, (1, 2)))
    assert RetryCounts(path).get("dedup:tag") == RetryState(3, 100.0, (1, 2))
    RetryCounts(path).clear("dedup:tag")
    assert RetryCounts(path).get("dedup:tag") == RetryState()


@pytest.mark.asyncio
async def test_warnings_reach_task_detail(repo: Repository) -> None:
    warning = TaskWarning(step="下载图片", subject="ABC-001", reason="超时", count=2)
    payload = TaskResult(success=True, warnings=[warning]).as_dict()
    assert from_result(payload) == [warning]
    assert TaskResult(success=True, result={"a": 1}).as_dict() == {"a": 1}  # 没有警告时原样

    task = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-001"})
    task.result = payload
    response = to_resp(TaskResponse, task)
    assert response.result is None  # 内部键不当结果载荷
