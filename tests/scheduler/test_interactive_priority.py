"""交互任务提档 (``worker.interactive_priority``): 用户手动点的任务排在批量刮削前面, 设为 0 关闭."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, WorkerConfig
from amane.db.models import TaskStatus, TaskType
from amane.scheduler.interactive import align_queued_priorities, interactive_priority

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _hot(value: int) -> HotSettings:
    return HotSettings(worker=WorkerConfig(interactive_priority=value))


@pytest.mark.parametrize(
    ("value", "task_type", "count", "expected"),
    [
        (10, TaskType.ACTOR_SCRAPE, 1, 10),
        (10, TaskType.REVIEW_REJUDGE, 1, 0),  # 管理类任务另走 submission_priority
        (10, TaskType.ACTOR_SCRAPE, 3, 10),
        (10, TaskType.ACTOR_SCRAPE, 100, 0),  # 大批量不提档
        (10, TaskType.SCRAPE, 1, 0),  # 刮削 (含重审排出的后续) 不提档
        (0, TaskType.ACTOR_SCRAPE, 1, 0),  # 关闭
        (25, TaskType.DISCARD, 1, 25),
    ],
)
def test_interactive_priority(value: int, task_type: TaskType, count: int, expected: int) -> None:
    assert interactive_priority(_hot(value), task_type, count) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_align_queued_priorities_resets_legacy_when_disabled(repo: Repository) -> None:
    actor = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1}, priority=10)
    scrape = await repo.create_task(TaskType.SCRAPE, {"number": "A-1"})
    assert await align_queued_priorities(repo, _hot(10)) == 0
    assert (await repo.get_task(actor.id)).priority == 10  # type: ignore[union-attr, arg-type]
    assert await align_queued_priorities(repo, _hot(0)) == 1  # 关闭: 存量的 10 改回 0
    assert (await repo.get_task(actor.id)).priority == 0  # type: ignore[union-attr, arg-type]
    assert (await repo.get_task(actor.id)).status is TaskStatus.QUEUED  # type: ignore[union-attr, arg-type]
    assert (await repo.get_task(scrape.id)).priority == 0  # type: ignore[union-attr, arg-type]
