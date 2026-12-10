"""批量清除任务时暂时保留刮削类任务记录 (迁移要用它的各站 outcomes 补抓取时间); 单条删除不受影响."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.db.models import RETAINED_TASK_NOTE, Task, TaskGroupKind, TaskStatus, TaskType
from tests.helpers import finish_task

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _finished(repo: Repository, task_type: TaskType, group_id: int | None = None) -> int:
    task = await repo.create_task(task_type=task_type, payload={}, group_id=group_id)
    assert task.id is not None
    await finish_task(repo, task.id)
    return task.id


async def test_group_clear_keeps_scrape_tasks_and_says_so(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    scrape = await _finished(repo, TaskType.SCRAPE, gid)
    actor = await _finished(repo, TaskType.ACTOR_SCRAPE, gid)
    cleanup = await _finished(repo, TaskType.CLEANUP, gid)

    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()

    assert res["deleted_tasks"] == 1
    assert res["skipped_retained"] == 2
    assert res["skipped_status"] == 0
    assert res["note"] == RETAINED_TASK_NOTE
    assert res["groups"][0]["skipped_retained"] == 2
    assert await repo.get_task(cleanup) is None
    assert await repo.get_task(scrape) is not None
    assert await repo.get_task(actor) is not None
    assert await repo.get_task_group(gid) is not None  # 组里还留着任务, 组行不删


async def test_group_clear_with_failed_still_keeps_scrape(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={}, group_id=group.id)
    assert task.id is not None
    await repo.fail_task(task.id, error="boom")
    res = (await client.post("task-groups/clear", json={"group_ids": [group.id], "include_failed": True})).json()
    assert res["deleted_tasks"] == 0
    assert await repo.get_task(task.id) is not None


async def test_batch_delete_by_filter_keeps_scrape(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    scrape = await _finished(repo, TaskType.SCRAPE)
    other = await _finished(repo, TaskType.CLEANUP)

    res = (await client.post("tasks/batch", json={"action": "delete", "status": ["done"]})).json()

    assert res["affected"] == 1
    assert res["skipped_retained"] == 1
    assert res["note"] == RETAINED_TASK_NOTE
    assert await repo.get_task(scrape) is not None
    assert await repo.get_task(other) is None


async def test_deleting_by_explicit_id_still_works_for_scrape(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """界面的单条删除按 id 点名走批量接口: 用户手动指认的不拦."""
    scrape = await _finished(repo, TaskType.SCRAPE)
    res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [scrape]})).json()
    assert res["affected"] == 1
    assert res["skipped_retained"] == 0
    assert await repo.get_task(scrape) is None


async def test_nothing_retained_means_no_note(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    other = await _finished(repo, TaskType.CLEANUP)
    res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [other]})).json()
    assert res["affected"] == 1
    assert res["skipped_retained"] == 0
    assert res["note"] is None


async def _parent_with_done_scrape_child(repo: Repository, group_id: int | None = None) -> tuple[int, int]:
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group_id)
    await repo.claim_next_task()
    [child] = await repo.complete_task_with_followups(
        parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "R-1"}, 0)]
    )
    assert child.id is not None and parent.id is not None
    await finish_task(repo, child.id)
    return parent.id, child.id


async def test_batch_parent_kept_for_retained_child_is_not_reported_as_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """父任务因后续刮削任务被保留而留下时, 原因不能写成「后续有失败」."""
    parent, child = await _parent_with_done_scrape_child(repo)
    res = (await client.post("tasks/batch", json={"action": "delete", "status": ["done"]})).json()
    assert res["affected"] == 0
    assert res["skipped_retained"] == 1
    assert res["skipped_failed_descendants"] == 0
    assert res["skipped_pending_descendants"] == 0
    assert res["skipped_other_descendants"] == 1
    assert await repo.get_task(parent) is not None
    assert await repo.get_task(child) is not None


async def test_batch_parent_with_failed_child_still_reported_as_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    parent, child = await _parent_with_done_scrape_child(repo)
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == child).values(status=TaskStatus.FAILED, error="boom"))
        await session.commit()
    res = (await client.post("tasks/batch", json={"action": "delete", "status": ["done"]})).json()
    assert res["skipped_failed_descendants"] == 1
    assert res["skipped_other_descendants"] == 0
    assert await repo.get_task(parent) is not None


async def test_group_clear_parent_kept_for_retained_child_is_not_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    parent, _child = await _parent_with_done_scrape_child(repo, gid)
    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
    assert res["skipped_failed_descendants"] == 0
    assert res["skipped_pending_descendants"] == 0
    assert res["skipped_retained"] == 1
    assert await repo.get_task(parent) is not None
