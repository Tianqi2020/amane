"""启动时不自动放回以前失败的、会改片库文件的任务 (Q386). 只从启动补做的函数进."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

import pytest

from amane.config.manager import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.scheduler.revive import revive_transient_failed

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.parametrize("task_type", [TaskType.TRANSCODE_REPLACE, TaskType.NFO_FIELD_SYNC])
@pytest.mark.asyncio
async def test_an_old_failure_that_would_rewrite_library_files_stays_failed(
    repo: Repository, task_type: TaskType
) -> None:
    """(Q386) 以前因一时故障失败的换片 / 改 NFO 任务: 启动时仍是失败, 不重新排队."""
    task = await repo.create_task(task_type, {})
    assert task.id is not None
    await repo.fail_task(task.id, "database is locked")
    # 修补后多收一个热设置; 两种签名都从同一个入口调
    revive: Any = revive_transient_failed
    extra = (HotSettings(),) if len(inspect.signature(revive_transient_failed).parameters) > 2 else ()

    await revive(repo, (task_type,), *extra)

    left = await repo.get_task(task.id)
    assert left is not None and left.status == TaskStatus.FAILED
