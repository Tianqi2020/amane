"""(fork, Q627 ⑦) 删掉的任务从修改记录放回时, 任务日志目录一起回来."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskGroupKind, TaskType
from amane.observability.recorder import task_dir_for
from tests.helpers import finish_task

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _done_with_log(app: FastAPI, repo: Repository, group_id: int | None = None) -> tuple[int, Path]:
    task = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={}, group_id=group_id)
    assert task.id is not None
    await finish_task(repo, task.id)
    log = task_dir_for(app.state.runtime.config.cold.log_dir, task.id) / "task.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("kept", encoding="utf-8")
    return task.id, log


@pytest.mark.usefixtures("retain_nothing")  # 清除请求默认保留刮削类任务
@pytest.mark.parametrize("via", ["batch", "group"])
async def test_restoring_a_deleted_task_brings_its_log_back(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None, via: str
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    task_id, log = await _done_with_log(app, repo, group.id)
    if via == "batch":
        body = {"action": "delete", "task_ids": [task_id]}
        assert (await client.post("tasks/batch", json=body)).status_code == 200
    else:
        assert (await client.post(f"task-groups/{group.id}/clear", json={})).status_code == 200
    assert await repo.get_task(task_id) is None and not log.exists()

    records, _ = await repo.list_undo_records(kind="task_delete", limit=1)
    assert await repo.restore_undo(records[0].id or 0) is not None

    assert await repo.get_task(task_id) is not None
    assert log.is_file() and log.read_text(encoding="utf-8") == "kept"
