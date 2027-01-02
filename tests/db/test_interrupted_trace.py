"""(fork, Q491) 启动清扫、续跑与批量取消: 日志里逐件列出任务号, 不只记件数."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from structlog.testing import capture_logs

from amane.app.resume import discard_all, restart_unfinished
from amane.enums import TaskType

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _listed(logs: list[Any], key: str) -> list[int]:
    return sorted(i for entry in logs for i in entry.get(key, ()))


async def _task(repo: Repository, task_type: TaskType, payload: dict[str, Any] | None = None) -> int:
    task = await repo.create_task(task_type=task_type, payload=payload or {})
    assert task.id is not None
    return task.id


@pytest.mark.asyncio
async def test_startup_sweep_lists_task_ids(repo: Repository) -> None:
    scrape, organize = await _task(repo, TaskType.SCRAPE), await _task(repo, TaskType.ORGANIZE)
    await repo.claim_next_task()
    await repo.claim_next_task()

    with capture_logs() as logs:
        assert await repo.recover_interrupted_tasks() == (1, 1)

    assert _listed(logs, "requeued_ids") == [scrape]
    assert _listed(logs, "failed_ids") == [organize]


@pytest.mark.asyncio
async def test_discarding_unfinished_tasks_lists_task_ids(repo: Repository) -> None:
    ids = [await _task(repo, TaskType.SCRAPE, {"number": n}) for n in ("ABC-1", "ABC-2")]

    with capture_logs() as logs:
        await discard_all(repo, set(ids))

    assert _listed(logs, "task_ids") == ids


@pytest.mark.asyncio
async def test_restarting_unfinished_tasks_lists_old_and_new_ids(repo: Repository) -> None:
    old = await _task(repo, TaskType.SCRAPE, {"number": "ABC-1"})

    with capture_logs() as logs:
        await restart_unfinished(repo, {old})

    new = [task.id for task in await repo.find_tasks(task_types=[TaskType.SCRAPE]) if task.id != old]
    assert _listed(logs, "task_ids") == [old]
    assert _listed(logs, "created_ids") == new
