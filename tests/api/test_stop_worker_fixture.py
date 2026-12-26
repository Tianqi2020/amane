"""(fork) ``stop_worker`` 之后不会再有 worker 认领任务: 改设置重建出来的那个也一样."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskStatus, TaskType
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_rebuilt_by_a_settings_change_never_claims(
    client: AsyncClient, repo: Repository, app: FastAPI, stop_worker: None
) -> None:
    runtime = app.state.runtime
    before = runtime.worker
    assert (await client.patch("config", json={"watermark": {"enabled": True}})).status_code == 200
    rebuilt = runtime.worker
    assert rebuilt is not before
    task = await repo.create_task(TaskType.OUTPUTS_CHECK, {})
    # 主循环退出即再也不会认领
    await asyncio.wait_for(rebuilt.wait_stopped(), LOAD_TOLERANT_TIMEOUT)
    assert rebuilt._main_task is not None and rebuilt._main_task.done()
    row = await repo.get_task(task.id or 0)
    assert row is not None and row.status is TaskStatus.QUEUED
