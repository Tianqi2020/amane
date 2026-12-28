"""(fork) 一时资源不够 (连接池超时 / 数据库被锁 / 磁盘忙) 的任务退回队列, 次数有上限; 连接池按并发给够并告警."""

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
import structlog
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from amane import transient
from amane.db.engine import create_async_engine_from_path
from amane.db.models import TaskStatus, TaskType
from amane.db.pool import WatchedQueuePool, pool_limits
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from amane.db.repository import Repository

POOL_ERROR = "QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00"


class Failing(TaskHandler):
    payload_type = dict

    def __init__(self, error: BaseException | str) -> None:
        self.error = error
        self.calls = 0

    async def handle(self, payload: dict):
        self.calls += 1
        if isinstance(self.error, str):
            return TaskResult(success=False, error=self.error)
        raise self.error


async def run_once(repo: Repository, task_type: TaskType, handler: TaskHandler) -> None:
    worker = AsyncWorker(repo, {task_type: handler}, poll_interval=0.02)
    worker.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            await worker._done_queue.get()
    finally:
        worker.retire()
        await worker.wait_stopped()
        with suppress(Exception):
            await worker.drain()


def test_classifies_only_resource_shortage() -> None:
    assert transient.transient_reason(PoolTimeoutError(POOL_ERROR)) == "数据库连接不够用"
    assert transient.transient_reason("(sqlite3.OperationalError) database is locked") is not None
    try:
        try:
            raise OSError("disk I/O error")
        except OSError as inner:
            raise RuntimeError("write failed") from inner
    except RuntimeError as outer:
        assert transient.transient_reason(outer) is not None
    assert transient.transient_reason(ValueError("番号不存在")) is None
    assert transient.transient_reason("HTTP 403") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [PoolTimeoutError(POOL_ERROR), POOL_ERROR])
async def test_deferred_then_limited(repo: Repository, monkeypatch: pytest.MonkeyPatch, error) -> None:
    # 两次间隔都不能是 0: 报完成到 ``retire`` 之间主循环仍在认领, 立刻到点的任务会在同一轮里被再跑一次
    monkeypatch.setattr("amane.scheduler.worker.RETRY_DELAYS_S", (3600.0, 3600.0))
    task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1})
    assert task.id is not None
    handler = Failing(error)
    await run_once(repo, TaskType.ACTOR_SCRAPE, handler)

    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.QUEUED
    assert "第 1/2 次" in (saved.error or "")
    assert await repo.claim_next_task() is None  # 时刻没到

    # 到点后: 第二次仍失败再退一次, 第三次次数用完记失败
    monkeypatch.setattr("amane.db.repos.task_transient.time.time", lambda: 4_000_000_000.0)
    await run_once(repo, TaskType.ACTOR_SCRAPE, handler)
    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.QUEUED
    assert "第 2/2 次" in (saved.error or "")
    assert handler.calls == 2
    monkeypatch.setattr("amane.db.repos.task_transient.time.time", lambda: 5_000_000_000.0)
    await run_once(repo, TaskType.ACTOR_SCRAPE, handler)
    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.FAILED
    assert "自动再试 2 次后仍因数据库连接不够用" in (saved.error or "")
    assert handler.calls == 3


@pytest.mark.asyncio
async def test_ordinary_failure_not_retried(repo: Repository) -> None:
    task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1})
    assert task.id is not None
    await run_once(repo, TaskType.ACTOR_SCRAPE, Failing("站点没有这个人"))
    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.FAILED and saved.error == "站点没有这个人"


@pytest.mark.asyncio
async def test_unsafe_type_fails_with_chinese_reason(repo: Repository) -> None:
    task = await repo.create_task(TaskType.DELETE, {})
    assert task.id is not None
    await run_once(repo, TaskType.DELETE, Failing(POOL_ERROR))
    saved = await repo.get_task(task.id)
    assert saved is not None and saved.status is TaskStatus.FAILED
    assert (saved.error or "").startswith("数据库连接不够用")


@pytest.mark.asyncio
async def test_requeue_old_failures_survives_interrupt(repo: Repository) -> None:
    """启动时补做旧的失败; 认领后强行中断再启动, 仍回到队列并能认领; 只补一次."""
    old = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})
    other = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 8})
    redone = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 9})
    assert old.id is not None and other.id is not None and redone.id is not None
    await repo.fail_task(old.id, error=POOL_ERROR)
    await repo.fail_task(other.id, error="站点没有这个人")
    await repo.fail_task(redone.id, error=POOL_ERROR)
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 9})  # 之后已经重新排过

    assert await repo.requeue_transient_failed([TaskType.ACTOR_SCRAPE]) == 1
    assert await repo.requeue_transient_failed([TaskType.ACTOR_SCRAPE]) == 0
    claimed = [await repo.claim_next_task(), await repo.claim_next_task()]
    assert old.id in [t.id for t in claimed if t is not None]
    await repo.recover_interrupted_tasks([TaskType.ACTOR_SCRAPE])  # 进程被强杀后启动清扫
    saved = await repo.get_task(old.id)
    assert saved is not None and saved.status is TaskStatus.QUEUED


@pytest.mark.asyncio
async def test_pool_sized_by_concurrency_and_warns(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert pool_limits(4, 0) == (10, 40)
    assert pool_limits(32, 200) == (10, 464)
    engine = await create_async_engine_from_path(tmp_path / "p.db", pool=(1, 0))
    try:
        with structlog.testing.capture_logs() as logs:
            structlog.contextvars.bind_contextvars(task_id=42, task_type="scrape")
            held = await engine.connect()
            structlog.contextvars.clear_contextvars()
            # 建库时的连接在忙机器上也可能超过告警时间并占掉限频窗口: 占住唯一的连接之后才调短并清零
            monkeypatch.setattr(WatchedQueuePool, "warn_after", 0.05)
            engine.pool._last_warn = float("-inf")  # type: ignore[attr-defined]
            waiter = asyncio.create_task(engine.connect().start(), name="waiter")
            async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
                while not any(e["event"] == "waiting for a database connection" for e in logs):
                    await asyncio.sleep(0.01)
            await held.close()
            await (await waiter).close()
        warning = next(e for e in logs if e["event"] == "waiting for a database connection")
        assert warning["waiting"] == 1 and warning["holders"][0].startswith("task 42 scrape")
    finally:
        await engine.dispose()
