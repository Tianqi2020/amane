"""修改记录与字段改动里的 ``task:<任务号>`` 读出时换成发起人."""

import pytest

from amane import operator_context
from amane.api.support.task_origin import task_origins
from amane.db.models import Task
from amane.db.repository import Repository
from amane.enums import TaskType

pytestmark = pytest.mark.asyncio


async def test_task_origins_name_whoever_started_the_task(repo: Repository) -> None:
    with operator_context.as_operator("ui"):
        clicked = await repo.create_task(TaskType.CLEANUP, {})
    scheduled = await repo.create_task(TaskType.CLEANUP, {})
    derived = await repo.create_task(TaskType.CLEANUP, {})  # 由点出来的那个任务派生: 自己没记, 链根是它
    async with repo._session() as session:
        row = await session.get(Task, derived.id)
        assert row is not None
        row.root_task_id = clicked.id
        session.add(row)
        await session.commit()
    values = [f"task:{clicked.id}", f"task:{derived.id}", f"task:{scheduled.id}", "task:999999", "ui", None]

    assert await task_origins(repo, values) == {f"task:{clicked.id}": "ui", f"task:{derived.id}": "ui"}
