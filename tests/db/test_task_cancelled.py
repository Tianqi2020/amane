"""(fork) 取消的任务 (含系统改排) 不算失败: 计数、按「失败」筛选、上级的「后续失败」、接口字段."""

from typing import TYPE_CHECKING

import pytest

from amane.api.models.tasks import TaskListItem
from amane.db.models import TaskStatus, TaskType, system_cancel_error
from amane.utils.model import to_resp

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_cancelled_is_not_failed(repo: Repository) -> None:
    parent = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-001"})
    assert parent.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None
    children = await repo.complete_task_with_followups(
        parent.id,
        {},
        [("a", TaskType.ACTOR_SCRAPE, {"actor_id": 1}, 0), ("b", TaskType.ACTOR_SCRAPE, {"actor_id": 2}, 0)],
    )
    cancelled, failed = (c.id for c in children)
    assert cancelled is not None and failed is not None
    await repo.fail_task(cancelled, error=system_cancel_error("改排: 测试"))

    # 只有下级被取消: 上级没有「后续失败」
    assert (await repo.descendant_counts([parent.id])).get(parent.id, (0, 0))[1] == 0
    assert await repo.cancelled_child_counts([parent.id]) == {parent.id: 1}
    await repo.fail_task(failed, error="站点没有这个人")

    assert (await repo.descendant_counts([parent.id]))[parent.id][1] == 1
    assert await repo.count_tasks([TaskStatus.FAILED]) == 1
    assert [t.id for t in await repo.list_tasks([TaskStatus.FAILED])] == [failed]
    assert await repo.count_tasks() == 3  # 不按状态筛时一条不少

    rows = {t.id: to_resp(TaskListItem, t) for t in await repo.list_tasks()}
    assert rows[cancelled].cancelled and not rows[failed].cancelled and not rows[parent.id].cancelled
    group_id = parent.group_id
    assert group_id is not None
    stats = (await repo.task_group_stats([group_id]))[group_id]
    assert (stats.total.failed, stats.total.cancelled) == (1, 1)
    listed, total = await repo.list_group_tasks(group_id, statuses=[TaskStatus.FAILED], films_only=False)
    assert total == 1 and listed[0].id == failed
