"""(fork, Q491) 被清扫的任务在自己的 ``task.log`` 里有结局行."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Task, TaskStatus
from amane.enums import TaskType

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.asyncio
async def test_swept_task_gets_an_outcome_line(app: FastAPI, tmp_path: Path) -> None:
    async with app.router.lifespan_context(app):
        repo = app.state.runtime.repo
        async with repo._write_session() as session:  # 直接放一行 RUNNING: 排队的会被执行器认领走
            task = Task(type=TaskType.ORGANIZE, status=TaskStatus.RUNNING, payload={})
            session.add(task)
            await session.commit()
            task_id = task.id
        task_log = tmp_path / "logs" / "tasks" / f"task-{task_id}" / "task.log"
        task_log.parent.mkdir(parents=True)
        task_log.write_text('{"event": "started"}\n', encoding="utf-8")

    lines = task_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and "task interrupted" in lines[1], lines
