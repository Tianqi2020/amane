"""(fork) 整理只由用户本人发起: 任务被放回队列或重试时, 载荷里会引出整理的字段一律去掉并告警 (「重试」按钮没写整理)."""

import ast
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

import amane
from amane import failures, transient
from amane.agent.bridge import AgentRuntimeBridge
from amane.agent.task_ops import build_task_ops_capability
from amane.agent.tools import AgentDeps
from amane.app.alerts import AlertBoard
from amane.db import Repository, TaskStatus, TaskType
from amane.db.models import FacetKind, Task
from amane.db.repo_types import FacetRename
from amane.db.repos.task_transient import ORGANIZE_TRIGGERS, RESULT_KEY
from amane.handlers import models as payload_models
from amane.handlers.nfo_field_sync import nfo_sync_payload
from amane.scheduler.interrupted import alert_organize_dropped
from amane.scheduler.worker import REQUEUE_ON_SHUTDOWN
from tests.agent.support import ToolCallContext, tool_fn


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _payload() -> dict:
    sync = nfo_sync_payload([FacetRename(kind=FacetKind.STUDIO, old="旧片商", new="新片商")], [1, 2], reorganize=True)
    assert sync is not None
    return sync.model_dump(mode="json")


async def _running(repo: Repository) -> int:
    task = await repo.create_task(TaskType.NFO_FIELD_SYNC, _payload())
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None and claimed.id == task.id
    return claimed.id


def _told(board: AlertBoard) -> str:
    return str([item.params for item in board.items()])


async def _check_dropped(repo: Repository, board: AlertBoard, task_id: int) -> None:
    task = await repo.get_task(task_id)
    assert task is not None
    assert task.payload["reorganize"] is False
    text = _told(board)
    assert "旧片商→新片商" in text and "2 部" in text and "整理" in text


@pytest.mark.asyncio(loop_scope="function")
async def test_requeue_after_interrupt(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    assert await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN) == (1, 0)
    await _check_dropped(repo, board, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_alert_comes_back_after_restart(repo: Repository, board: AlertBoard) -> None:
    """关停时放回的, 告警栏在进程内: 下次启动要能再说一次."""
    task_id = await _running(repo)
    await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN)
    fresh = AlertBoard()
    failures.bind(fresh)
    assert await alert_organize_dropped(repo) == 1
    await _check_dropped(repo, fresh, task_id)
    await repo.claim_next_task()
    await repo.complete_task(task_id, {"type": "nfo_field_sync"})
    assert await alert_organize_dropped(repo) == 1  # 做完也还没整理
    assert await alert_organize_dropped(repo, now=datetime.now(UTC) + timedelta(days=8)) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_deferred_retry(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    assert await repo.defer_task(task_id, count=1, not_before=time.time() + 60, note="等一会")
    await _check_dropped(repo, board, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_deferred_with_new_payload(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    assert await repo.defer_task(task_id, count=1, not_before=0, note="等一会", payload=_payload())
    await _check_dropped(repo, board, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_partial_retry_child(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    await repo.complete_task(task_id, {"type": "nfo_field_sync"})
    child = await repo.create_retry_task(task_id, _payload(), count=1, not_before=0, note="稍后")
    assert child is not None
    await _check_dropped(repo, board, child)


@pytest.mark.asyncio(loop_scope="function")
async def test_old_transient_failure_revived(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    await repo.fail_task(task_id, error="(sqlite3.OperationalError) database is locked")
    assert await repo.requeue_transient_failed([TaskType.NFO_FIELD_SYNC]) == 1
    await _check_dropped(repo, board, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_already_waiting_retry_is_dropped_at_startup(repo: Repository, board: AlertBoard) -> None:
    """升级前就退回队列等着自动再试的 (结果里带 ``_transient``) 也不能带整理跑."""
    task = await repo.create_task(TaskType.NFO_FIELD_SYNC, _payload())
    waiting = await repo.create_task(TaskType.NFO_FIELD_SYNC, _payload())  # 用户提交、还没跑过: 不动
    async with repo._write_session() as session:  # pyright: ignore[reportPrivateUsage]
        row = await session.get(Task, task.id)
        assert row is not None
        row.result = {RESULT_KEY: {"count": 1, "not_before": 0}}
        session.add(row)
        await session.commit()
    await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN)
    assert task.id is not None and waiting.id is not None
    await _check_dropped(repo, board, task.id)
    untouched = await repo.get_task(waiting.id)
    assert untouched is not None and untouched.payload["reorganize"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_user_retry_drops_reorganize(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    await repo.fail_task(task_id, error="出错")
    failed = await repo.get_task(task_id)
    assert failed is not None
    [clone] = await repo.retry_tasks([failed])
    assert clone.id is not None and clone.id != task_id
    await _check_dropped(repo, board, clone.id)
    fresh = AlertBoard()
    failures.bind(fresh)
    assert await alert_organize_dropped(repo) == 1  # 重启后还能再说一次


@pytest.mark.asyncio(loop_scope="function")
async def test_agent_retry_drops_reorganize(repo: Repository, board: AlertBoard) -> None:
    task_id = await _running(repo)
    await repo.fail_task(task_id, error="出错")
    deps = cast("AgentDeps", SimpleNamespace(repo=repo, external=False, bridge=AgentRuntimeBridge()))
    out = await tool_fn(build_task_ops_capability(), "retry_task")(
        ToolCallContext(deps, tool_call_approved=True), task_id=task_id
    )
    await _check_dropped(repo, board, out["task_id"])


@pytest.mark.asyncio(loop_scope="function")
async def test_user_organize_retry_is_untouched(repo: Repository, board: AlertBoard) -> None:
    task = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1})
    await repo.claim_next_task()
    assert task.id is not None
    await repo.fail_task(task.id, error="出错")
    failed = await repo.get_task(task.id)
    assert failed is not None
    [clone] = await repo.retry_tasks([failed])
    assert clone.type is TaskType.ORGANIZE and clone.payload == {"library_id": 1} and not board.items()


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_by_sweep_keeps_reorganize(repo: Repository, board: AlertBoard) -> None:
    """连续中断到上限记失败的没有被放回: 载荷不动 (按重试时才去掉)."""
    task_id = await _running(repo)
    await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN, count_types=(TaskType.NFO_FIELD_SYNC,), max_interrupts=1)
    task = await repo.get_task(task_id)
    assert task is not None and task.status is TaskStatus.FAILED
    assert task.payload["reorganize"] is True and RESULT_KEY not in (task.result or {}) and not board.items()


@pytest.mark.asyncio(loop_scope="function")
async def test_without_reorganize_says_nothing(repo: Repository, board: AlertBoard) -> None:
    await repo.create_task(TaskType.NFO_FIELD_SYNC, {**_payload(), "reorganize": False})
    await repo.claim_next_task()
    await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN)
    assert not board.items() and await alert_organize_dropped(repo) == 0


# --- 守护: 自动放回的任务里, 凡会引出整理的都登记过 ---

AUTO_REQUEUED = set(REQUEUE_ON_SHUTDOWN) | set(transient.NETWORK_RETRY_TYPES)

NO_TRIGGER_NEEDED = {
    "api/routes/duplicate_reviews.py": "接口: 用户处理查重",
    "api/routes/identity_reviews.py": "接口: 用户处理待审",
    "api/routes/nfo_reviews.py": "接口: 用户处理待审",
    "api/routes/series_folder_reviews.py": "接口: 用户处理待审",
    "api/support/provenance_redo.py": "接口: 用户点重做",
    "handlers/actor_organize_followup.py": "自动补排只排开了自动整理的库; 不限库的只有用户点按钮那条",
    "handlers/duration_review.py": "补排只排开了自动整理的库",
    "handlers/file.py": "整理对账补排只排开了自动整理的库",
    "handlers/scrape.py": "只给开了自动整理的库链整理",
}
"""会建整理任务、但不靠载荷字段开关的源文件及理由."""

TRIGGERED_BY_FIELD = {"handlers/nfo_field_sync.py": TaskType.NFO_FIELD_SYNC}


def _organize_creators() -> set[str]:
    root = Path(amane.__file__).parent
    found: set[str] = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in ("OrganizePayload", "enqueue_organize", "enqueue_organize_for_files") or (
                name in ("FollowupTask", "create_task", "create_tasks", "Task")
                and any(ast.unparse(a) == "TaskType.ORGANIZE" for a in [*node.args, *[k.value for k in node.keywords]])
            ):
                found.add(path.relative_to(root).as_posix())
    return found


def test_every_organize_creator_is_accounted_for() -> None:
    assert _organize_creators() == set(NO_TRIGGER_NEEDED) | set(TRIGGERED_BY_FIELD)
    assert all(kind in ORGANIZE_TRIGGERS for kind in TRIGGERED_BY_FIELD.values())


def test_organize_fields_of_requeued_payloads_are_registered() -> None:
    """载荷里名字带 organize、默认不开的字段 = 打开后会引出整理."""
    seen: dict[TaskType, str] = {}
    for model in vars(payload_models).values():
        fields = getattr(model, "model_fields", None)
        if not isinstance(model, type) or not model.__name__.endswith("Payload") or not fields:
            continue
        for name, field in fields.items():
            if "organize" not in name or field.default is not False or name.startswith(("no_", "skip_")):
                continue
            seen[_type_of(model)] = name
    assert {k: v for k, v in seen.items() if k in AUTO_REQUEUED} == ORGANIZE_TRIGGERS


def _type_of(model: type) -> TaskType:
    snake = "".join(f"_{c}" if c.isupper() else c for c in model.__name__.removesuffix("Payload")).strip("_")
    return TaskType(snake.lower())
