"""升级前就排着的 115 整理任务 (载荷里没记看过的清单): 启动时系统取消并告警, 撤销与新载荷照常 (R-94)."""

import inspect

import pytest

from amane.app import bootstrap
from amane.app.alerts import AlertBoard
from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers.cloud115_stale import STALE_APPLY_ALERT, cancel_unreviewed_applies

pytestmark = pytest.mark.asyncio(loop_scope="function")

OLD: dict[str, object] = {"kinds": ["junk"], "until_done": False, "archive_mode": "move"}
NEW: dict[str, object] = {**OLD, "seen": []}
UNDO: dict[str, object] = {"kinds": [], "undo_batch": 7}


async def test_only_queued_old_payloads_are_cancelled(repo: Repository) -> None:
    ids = [(await repo.create_task(task_type=TaskType.CLOUD115_APPLY, payload=p)).id for p in (OLD, NEW, UNDO)]
    board = AlertBoard()

    assert await cancel_unreviewed_applies(repo, board) == 1

    tasks = {t.id: t for t in await repo.find_tasks(task_types=[TaskType.CLOUD115_APPLY])}
    old, new, undo = [tasks[i] for i in ids]
    assert old.status == TaskStatus.FAILED and "到 115 网盘 › 整理看当前清单后再点执行" in (old.error or "")
    assert (new.status, undo.status) == (TaskStatus.QUEUED, TaskStatus.QUEUED)
    [alert] = board.items()
    assert (alert.code, alert.params) == (STALE_APPLY_ALERT, {"count": "1"})
    assert await cancel_unreviewed_applies(repo, board) == 0


async def test_alert_comes_back_after_restart_until_a_new_apply(repo: Repository) -> None:
    for payload in (OLD, OLD):
        await repo.create_task(task_type=TaskType.CLOUD115_APPLY, payload=payload)
    assert await cancel_unreviewed_applies(repo, AlertBoard()) == 2
    await repo.create_task(task_type=TaskType.CLOUD115_APPLY, payload=UNDO)  # 撤销不算提交了新的整理

    board = AlertBoard()  # 重启: 告警只在内存里
    assert await cancel_unreviewed_applies(repo, board) == 0
    [alert] = board.items()
    assert (alert.code, alert.params) == (STALE_APPLY_ALERT, {"count": "2"})

    await repo.create_task(task_type=TaskType.CLOUD115_APPLY, payload=NEW)
    board = AlertBoard()
    assert await cancel_unreviewed_applies(repo, board) == 0
    assert board.items() == []


async def test_old_applies_are_cancelled_before_the_worker_can_claim_them() -> None:
    """启动顺序: 中断的任务放回之后、执行器开始认领之前取消 (R-94)."""
    source = inspect.getsource(bootstrap)
    steps = ('steps.run("interrupted_tasks"', '"cloud115_stale_apply"', "worker.start()")
    found = [source.index(step) for step in steps]
    assert found == sorted(found)
