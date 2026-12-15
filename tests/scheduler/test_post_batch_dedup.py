"""批量刮削全部结束后自动排导演 / 演员查重 (台账 Q210): 触发条件、只排一次、不回到被触发的分组."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import TaskGroupKind, TaskStatus, TaskType
from amane.handlers.models import ScrapePayload
from amane.scheduler.post_batch_dedup import MIN_BATCH_TASKS, PostBatchDedup

if TYPE_CHECKING:
    from amane.db.models import Task, TaskGroup
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

_AUTO_TYPES = {TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE}


async def _batch(
    repo: Repository, n: int, *, kind: TaskGroupKind = TaskGroupKind.BATCH_SUBMIT
) -> tuple[TaskGroup, list[Task]]:
    group = await repo.create_task_group(kind, "", {})
    tasks = await repo.create_tasks(
        TaskType.SCRAPE, [ScrapePayload(number=f"AUTO-{i}") for i in range(n)], group_id=group.id
    )
    return group, tasks


async def _finish(repo: Repository, tasks: list[Task], *, upto: int | None = None) -> None:
    """按入队顺序认领并完成前 ``upto`` 条 (缺省全部)."""
    for _ in tasks[:upto]:
        claimed = await repo.claim_next_task()
        assert claimed is not None
        assert claimed.id is not None
        await repo.complete_task(claimed.id, {})


async def _auto_tasks(repo: Repository) -> list[Task]:
    return [t for t in await repo.find_tasks() if t.type in _AUTO_TYPES]


def _dedup(repo: Repository, *, enabled: bool = True) -> PostBatchDedup:
    hot = HotSettings()
    hot.facet_dedup.auto_after_batch = enabled
    return PostBatchDedup(repo, lambda: hot)


async def test_finished_batch_queues_director_actor_dedup_and_site_id_merge(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    queued = await _auto_tasks(repo)
    assert [(t.type, t.payload.get("kind"), t.payload.get("name_check"), t.payload.get("dry_run")) for t in queued] == [
        (TaskType.FACET_DEDUP, "director", True, None),
        (TaskType.FACET_DEDUP, "actor", False, None),
        (TaskType.ACTOR_DUP_MERGE, None, None, False),
    ]
    # 自动查重进「零散任务」组, 不回到被触发的分组 (否则它们做完又触发, 无限循环).
    assert all(t.group_id != group.id for t in queued)
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert fresh.params["post_dedup"] is True


async def test_each_group_triggers_once(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    dedup = _dedup(repo)
    await dedup.on_groups([group.id])
    first = len(await _auto_tasks(repo))
    for task in await _auto_tasks(repo):
        assert task.id is not None
        await repo.delete_task(task.id)
    await dedup.on_groups([group.id])
    assert first == 3
    assert await _auto_tasks(repo) == []


async def test_group_still_running_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks, upto=MIN_BATCH_TASKS - 1)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []
    # 没做完的分组不写标记: 全部做完后仍能触发.
    await _finish(repo, tasks[-1:])
    await _dedup(repo).on_groups([group.id])
    assert len(await _auto_tasks(repo)) == 3


async def test_small_group_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS - 1)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_switch_off_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo, enabled=False).on_groups([group.id])
    assert await _auto_tasks(repo) == []
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert "post_dedup" not in fresh.params


async def test_already_queued_same_task_is_not_duplicated(repo: Repository) -> None:
    first_group, first = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, first)
    second_group, second = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, second)
    assert first_group.id is not None
    assert second_group.id is not None
    dedup = _dedup(repo)
    await dedup.on_groups([first_group.id])
    await dedup.on_groups([second_group.id])
    assert len(await _auto_tasks(repo)) == 3
    assert all(t.status == TaskStatus.QUEUED for t in await _auto_tasks(repo))


async def test_loose_group_never_triggers(repo: Repository) -> None:
    tasks = await repo.create_tasks(
        TaskType.SCRAPE, [ScrapePayload(number=f"LOOSE-{i}") for i in range(MIN_BATCH_TASKS)]
    )
    await _finish(repo, tasks)
    assert tasks[0].group_id is not None
    await _dedup(repo).on_groups([tasks[0].group_id])
    assert await _auto_tasks(repo) == []
