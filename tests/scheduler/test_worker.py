"""异步任务 worker 测试"""

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.config import HotSettings
from amane.db.models import RESULT_ERROR_KIND_KEY, Task, TaskErrorKind, TaskStatus, TaskType
from amane.handlers import ScrapePayload
from amane.handlers.protocol import FollowupTask, TaskHandler, TaskResult
from amane.scheduler import worker as worker_module
from amane.scheduler.worker import CANCEL_ERROR, SHUTDOWN_ERROR, AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from amane.db.repository import Repository


@dataclass
class Tracker:
    """记录 handler 被调用的参数和结果, 用于测试断言."""

    calls: list[dict] = field(default_factory=list)


class SuccessHandler(TaskHandler):
    payload_type = dict

    def __init__(self, tracker: Tracker | None = None):
        self.tracker = tracker

    async def handle(self, payload: dict):
        if self.tracker:
            self.tracker.calls.append(payload)
        return TaskResult(success=True, result={"echo": payload})


class FailHandler(TaskHandler):
    payload_type = dict

    def __init__(self, tracker: Tracker | None = None):
        self.tracker = tracker

    async def handle(self, payload: dict):
        if self.tracker:
            self.tracker.calls.append(payload)
        return TaskResult(success=False, error="intentional failure")


class BlockingHandler(TaskHandler):
    payload_type = dict

    def __init__(self, tracker: Tracker | None = None):
        self.tracker = tracker
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def handle(self, payload: dict):
        if self.tracker:
            self.tracker.calls.append(payload)
        self.started.set()
        await self.release.wait()
        return TaskResult(success=True, result={"blocked": True})


async def recv(worker: AsyncWorker, n: int, timeout: float = LOAD_TOLERANT_TIMEOUT) -> list[int]:
    """从 worker 的 done channel 接收 n 个完成信号."""
    ids = []
    async with asyncio.timeout(timeout):
        for _ in range(n):
            task_id = await worker._done_queue.get()
            ids.append(task_id)
    return ids


async def stop_worker(worker: AsyncWorker) -> None:
    """完整停机: 停认领 → 等主循环退出 → 处置活跃任务."""
    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("stop", ["held", "paused"])
async def test_worker_does_not_claim_a_type_held_while_the_claim_was_waiting(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """(fork) 认领用的排除清单是等写锁之前算的: 其间扣住类型 / 按下暂停后建出的任务, 不能被这一次认领领走."""
    hot = HotSettings()
    hot.worker.fair_share = False  # 一轮只认领一次: 开着时第一次是只取高优先级的那次, 本来就领不到
    tracker = Tracker()
    real_claim = repo.claim_next_task
    created: list[int] = []
    claimed_after = asyncio.Event()

    async def claim(*args: Any, **kwargs: Any) -> Task | None:
        first = not created
        if first:  # worker 这一轮的排除清单已经算好, 这时才扣住并建任务
            if stop == "held":
                hot.worker.held_types = [TaskType.SCRAPE]
            else:  # 暂停后放行: 放行不能让卡着的这次认领在暂停状态下开跑
                worker.set_paused(True)
                hot.worker.held_types = []
            task = await repo.create_task(task_type=TaskType.SCRAPE, payload=ScrapePayload(number="HELD-1"))
            assert task.id is not None
            created.append(task.id)
        result = await real_claim(*args, **kwargs)
        if first:
            claimed_after.set()
        return result

    monkeypatch.setattr(repo, "claim_next_task", claim)
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.SCRAPE: SuccessHandler(tracker)}, poll_interval=0.05, get_hot=lambda: hot
    )
    worker.start()
    try:
        await asyncio.wait_for(claimed_after.wait(), timeout=LOAD_TOLERANT_TIMEOUT)
        task = await repo.get_task(created[0])
        assert task is not None and task.status is TaskStatus.QUEUED
    finally:
        await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_retire_drain_stops_claiming(repo: Repository) -> None:
    """retire 后: 尚未结算的认领仍可落地; drain 返回后不再认领新任务."""
    tracker = Tracker()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: SuccessHandler(tracker)}, poll_interval=0.05)

    started = asyncio.Event()
    release = asyncio.Event()
    orig_claim = repo.claim_next_task
    blocked = True

    async def blocked_claim():
        nonlocal blocked
        if blocked:
            blocked = False
            started.set()
            await release.wait()
        return await orig_claim()

    # 实例级遮蔽: 仅阻塞 worker 主循环的第一次 claim, 模拟慢 DB 下尚未结算的认领
    repo.claim_next_task = blocked_claim  # type: ignore[method-assign]

    worker.start()
    await started.wait()  # worker 已进入 claim, 提交尚未完成

    worker.retire()
    drain_task = asyncio.create_task(worker.drain())
    await asyncio.sleep(0.05)
    assert not drain_task.done(), "drain 不得在 claim 结算前返回"

    # claim 尚未结算期间入队的任务允许被旧 worker 认领: 归属按认领开始时刻
    inflight = await repo.create_task(TaskType.SCRAPE, payload={"number": "IN-FLIGHT"})
    assert inflight.id is not None
    release.set()
    await asyncio.wait_for(drain_task, timeout=5)

    fetched = await repo.get_task(inflight.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.DONE
    assert tracker.calls == [{"number": "IN-FLIGHT"}]

    # drain 返回后新入队任务必须保持 QUEUED
    late = await repo.create_task(TaskType.SCRAPE, payload={"number": "LATE-1"})
    assert late.id is not None
    await asyncio.sleep(0.15)
    late_fetched = await repo.get_task(late.id)
    assert late_fetched is not None
    assert late_fetched.status == TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_drain_waits_for_inflight_claim(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """drain 不得取消进行中的认领.

    认领的 commit 被打断, 事务就不会正常结束: SQLite 写锁留在池里的连接上.
    """
    await repo.create_task(TaskType.SCRAPE, payload={"i": 0})

    claim_commit_started = asyncio.Event()
    release_claim_commit = asyncio.Event()
    real_commit = AsyncSession.commit
    armed = True

    async def _commit(self: AsyncSession) -> None:
        nonlocal armed
        if armed:
            armed = False
            claim_commit_started.set()
            await release_claim_commit.wait()
        await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", _commit)

    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: SuccessHandler()}, poll_interval=0.05)
    worker.start()
    await asyncio.wait_for(claim_commit_started.wait(), timeout=5)

    worker.retire()
    drain_task = asyncio.create_task(worker.drain())
    await asyncio.sleep(0.05)
    assert not drain_task.done(), "drain 提前返回: 进行中的认领被取消"

    release_claim_commit.set()
    await asyncio.wait_for(drain_task, timeout=5)

    # 事务已结束, 写锁释放: 后续写入不能撞上锁超时.
    await asyncio.wait_for(repo.create_task(TaskType.SCRAPE, payload={"i": 1}), timeout=5)


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_restarts_main_loop_after_crash(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """认领抛出异常只中断一轮循环: 退避重启后继续认领, 任务不因崩溃留在队列里."""
    monkeypatch.setattr(worker_module, "LOOP_RESTART_DELAY", 0.01)
    monkeypatch.setattr(worker_module, "LOOP_RESTART_MAX_DELAY", 0.02)

    crashes = 0
    real_claim = repo.claim_next_task

    async def flaky_claim() -> Task | None:
        nonlocal crashes
        crashes += 1
        if crashes <= 2:
            raise OperationalError("SELECT 1", None, Exception("database is locked"))
        return await real_claim()

    repo.claim_next_task = flaky_claim  # type: ignore[method-assign]

    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: SuccessHandler()}, poll_interval=0.05)
    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "RESTART-1"})
    assert t.id is not None
    worker.start()

    assert await recv(worker, 1) == [t.id]
    assert crashes > 2, "崩溃路径未被触发: 该用例失去鉴别力"
    await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_retire_interrupts_restart_backoff(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """retire 落在退避等待里: 立刻退出且不再拉起主循环, 不等满退避."""
    monkeypatch.setattr(worker_module, "LOOP_RESTART_DELAY", 30.0)
    monkeypatch.setattr(worker_module, "LOOP_RESTART_MAX_DELAY", 30.0)

    crashed = asyncio.Event()
    claims = 0

    async def always_crash() -> Task | None:
        nonlocal claims
        claims += 1
        crashed.set()
        raise OperationalError("SELECT 1", None, Exception("database is locked"))

    repo.claim_next_task = always_crash  # type: ignore[method-assign]

    worker = AsyncWorker(repo=repo, handlers={}, poll_interval=0.05)
    worker.start()
    await asyncio.wait_for(crashed.wait(), timeout=5)
    assert worker._main_task is not None and not worker._main_task.done(), "崩溃后 supervisor 已退出"

    worker.retire()
    await asyncio.wait_for(worker.wait_stopped(), timeout=5)
    assert claims == 1, "retire 后又拉起了一轮主循环"


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_retire_keeps_running_task(repo: Repository) -> None:
    """retire 不影响已认领任务; drain 等待它自然完成."""
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05)

    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "BLOCK-1"})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)

    worker.retire()
    await worker.wait_stopped()
    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.RUNNING

    drain_task = asyncio.create_task(worker.drain())
    await asyncio.sleep(0.05)
    assert not drain_task.done()

    handler.release.set()
    await asyncio.wait_for(drain_task, timeout=5)
    done = await repo.get_task(t.id)
    assert done is not None
    assert done.status == TaskStatus.DONE


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_shutdown_active_cancels_running(repo: Repository) -> None:
    """shutdown_active 在超时后取消活跃任务; 不写终态 (保持 RUNNING), 由关停清扫决定放回队列或标失败."""
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, shutdown_timeout=0)

    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "CANCEL-1"})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)

    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.RUNNING
    assert fetched.error is None


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_done_callback_writes_terminal_state(repo: Repository) -> None:
    """已登记但未首次调度即被取消的任务由 done callback 兜底写 FAILED."""
    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "PRESCHED"})
    assert t.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == t.id

    worker = AsyncWorker(repo=repo, handlers={})
    body_ran = False

    async def body() -> None:
        nonlocal body_ran
        body_ran = True

    asyncio_task = asyncio.create_task(body())
    asyncio_task.cancel()
    with suppress(asyncio.CancelledError):
        await asyncio_task
    assert body_ran is False

    worker._on_task_done(t.id, asyncio_task)
    assert worker.active_count == 0
    await asyncio.gather(*list(worker._cleanup_tasks))

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.error == CANCEL_ERROR


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_processes_task(repo: Repository) -> None:
    """Worker 拾取排队的任务并执行 handler"""
    tracker = Tracker()
    handlers = {TaskType.SCRAPE: SuccessHandler(tracker)}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "TEST-001"})

    worker.start()
    done_ids = await recv(worker, 1)
    await stop_worker(worker)

    assert done_ids == [t.id]
    assert tracker.calls == [{"number": "TEST-001"}]


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_handles_failure(repo: Repository) -> None:
    """Handler 返回失败时 worker 正确处理"""
    tracker = Tracker()
    handlers = {TaskType.SCRAPE: FailHandler(tracker)}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.SCRAPE, payload={"x": 1})

    worker.start()
    done_ids = await recv(worker, 1)
    await stop_worker(worker)

    assert done_ids == [t.id]
    assert tracker.calls == [{"x": 1}]


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_handles_exception(repo: Repository) -> None:
    """Worker 捕获 handler 异常而不崩溃"""
    called = []

    class CrashHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            called.append(payload)
            raise RuntimeError("boom")

    handlers = {TaskType.SCRAPE: CrashHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.SCRAPE, payload={"z": 9})

    worker.start()
    done_ids = await recv(worker, 1)
    await stop_worker(worker)

    assert done_ids == [t.id]
    assert called == [{"z": 9}]


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_respects_concurrency(repo: Repository) -> None:
    """Worker 限制并发任务执行数"""
    max_concurrent = 0
    current = 0
    lock = asyncio.Lock()
    # 两个任务同时在跑才放行; 原先靠固定的 0.05s 睡眠窗, 认领慢时第二个任务
    # 还没被认领第一个就已经结束, 观察不到并发.
    both_running = asyncio.Event()
    release = asyncio.Event()

    class ConcurrencyTracker(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            nonlocal max_concurrent, current
            async with lock:
                current += 1
                max_concurrent = max(max_concurrent, current)
                if current > 1:
                    both_running.set()
            await release.wait()
            async with lock:
                current -= 1
            return TaskResult(success=True, result={})

    handlers = {TaskType.SCRAPE: ConcurrencyTracker()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.02, concurrency=2)

    for i in range(4):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})

    worker.start()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        await both_running.wait()
    release.set()
    await recv(worker, 4)
    await stop_worker(worker)

    # 并发不应超过 2
    assert max_concurrent <= 2
    # 但应该有并发 (不是串行)
    assert max_concurrent == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_idle_when_no_tasks(repo: Repository) -> None:
    """队列为空时 worker 空闲等待且无错误"""
    handlers = {TaskType.SCRAPE: SuccessHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    worker.start()
    await asyncio.sleep(0.1)
    await stop_worker(worker)

    assert worker._done_queue.empty()


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_pause_skips_claim(repo: Repository) -> None:
    """暂停后不再认领排队任务; 恢复后继续."""
    tracker = Tracker()
    handlers = {TaskType.SCRAPE: SuccessHandler(tracker)}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "PAUSE-1"})
    assert t.id is not None
    worker.set_paused(True)
    worker.start()
    await asyncio.sleep(0.15)
    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.QUEUED
    assert tracker.calls == []

    worker.set_paused(False)
    await recv(worker, 1)
    await stop_worker(worker)
    assert tracker.calls == [{"number": "PAUSE-1"}]


@pytest.mark.asyncio(loop_scope="function")
async def test_claim_gate_waits_for_inflight_claim_then_blocks_new_ones(repo: Repository) -> None:
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05)
    claiming = asyncio.Event()
    release_claim = asyncio.Event()
    orig_claim = repo.claim_next_task

    async def slow_claim() -> Task | None:
        claiming.set()
        await release_claim.wait()
        return await orig_claim()

    repo.claim_next_task = slow_claim  # type: ignore[method-assign]
    first = await repo.create_task(TaskType.SCRAPE, payload={"number": "GATE-1"})
    assert first.id is not None
    worker.start()
    await asyncio.wait_for(claiming.wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    entered = asyncio.Event()
    leave = asyncio.Event()
    active_on_entry: list[int] = []

    async def holder() -> None:
        async with worker.claim_gate.hold():
            active_on_entry.append(worker.active_count)
            entered.set()
            await leave.wait()

    holding = asyncio.create_task(holder())
    await asyncio.sleep(0.05)
    assert not entered.is_set(), "在途的认领还没结束, 不能算挡住了"
    release_claim.set()
    await asyncio.wait_for(entered.wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    assert active_on_entry == [1]

    repo.claim_next_task = orig_claim  # type: ignore[method-assign]
    second = await repo.create_task(TaskType.SCRAPE, payload={"number": "GATE-2"})
    assert second.id is not None
    await asyncio.sleep(0.2)
    queued = await repo.get_task(second.id)
    assert queued is not None and queued.status == TaskStatus.QUEUED

    handler.release.set()
    leave.set()
    await holding
    await recv(worker, 2)
    await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_completes_with_followups(repo: Repository) -> None:
    """Handler 返回 followups 时, worker 完成事务内创建子任务并写 TaskLink."""

    class FollowupHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            return TaskResult(
                success=True,
                result={"ok": True},
                followups=[
                    FollowupTask(key="child-a", task_type=TaskType.SCRAPE, payload={"number": "FO-1"}),
                    FollowupTask(key="child-b", task_type=TaskType.CLEANUP, payload={}, priority=-1),
                ],
            )

    handlers = {TaskType.REFRESH: FollowupHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None

    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    done = await repo.get_task(t.id)
    assert done is not None
    assert done.status == TaskStatus.DONE
    assert done.result == {"ok": True}

    links = await repo.list_task_links(parent_task_id=t.id)
    assert {link.key for link in links} == {"child-a", "child-b"}
    children = await repo.list_tasks_by_root(t.id)
    assert {c.id for c in children} == {t.id, *{link.child_task_id for link in links}}
    by_key = {link.key: link.child_task_id for link in links}
    child_a = await repo.get_task(by_key["child-a"])
    assert child_a is not None and child_a.payload == {"number": "FO-1"}
    child_b = await repo.get_task(by_key["child-b"])
    assert child_b is not None and child_b.priority == -1


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_stores_result_on_failure(repo: Repository) -> None:
    """失败分支同样落库结果载荷 (handler 给了才写), 供详情面板解释失败原因."""

    class FailWithResultHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            return TaskResult(
                success=False, error="boom", result={"type": "refresh", "added": 0, "removed": 0, "scrape": 0}
            )

    handlers = {TaskType.REFRESH: FailWithResultHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None

    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.result == {"type": "refresh", "added": 0, "removed": 0, "scrape": 0}


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_stores_failure_result_on_crash(repo: Repository) -> None:
    """handler 抛出时, 它补的失败载荷照样落库 (站点事实不该随异常丢掉)."""

    class CrashWithResultHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            raise RuntimeError("boom")

        def failure_result(self, payload: dict):
            return {"type": "refresh", "added": 0, "removed": 0, "scrape": 0}

    handlers = {TaskType.REFRESH: CrashWithResultHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None

    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.result == {
        "type": "refresh",
        "added": 0,
        "removed": 0,
        "scrape": 0,
        "_error_detail": "RuntimeError: boom",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_crash_with_broken_failure_result(repo: Repository) -> None:
    """补交载荷的钩子自己抛错时不影响失败处理: 任务照样 FAILED, 载荷为空."""

    class BrokenHookHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            raise RuntimeError("boom")

        def failure_result(self, payload: dict):
            raise RuntimeError("hook exploded")

    handlers = {TaskType.REFRESH: BrokenHookHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None

    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert (fetched.error or "").startswith("内部出错")
    assert fetched.result == {"_error_detail": "RuntimeError: boom"}  # 失败载荷钩子出错: 只留报错原文


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_cancel_keeps_failure_result(repo: Repository) -> None:
    """取消同样落库 handler 补的失败载荷 (用不在重启放回队列白名单里的类型: 白名单里的类型被关停取消时保持 RUNNING)."""

    class BlockingWithResultHandler(BlockingHandler):
        def failure_result(self, payload: dict):
            return {"type": "refresh", "added": 0, "removed": 0, "scrape": 0}

    handler = BlockingWithResultHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.CLEANUP: handler}, poll_interval=0.05, shutdown_timeout=0)

    t = await repo.create_task(TaskType.CLEANUP, payload={"library_id": 1})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)

    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()

    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.error == SHUTDOWN_ERROR  # 这里是应用关闭, 不是用户取消
    assert fetched.result == {"type": "refresh", "added": 0, "removed": 0, "scrape": 0}


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_no_followups_on_failure(repo: Repository) -> None:
    """失败时不创建 on_success 后继."""

    class FailingFollowupHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            return TaskResult(
                success=False,
                error="boom",
                followups=[FollowupTask(key="child", task_type=TaskType.SCRAPE, payload={"number": "X"})],
            )

    handlers = {TaskType.REFRESH: FailingFollowupHandler()}
    worker = AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05)

    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None

    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    assert await repo.list_task_links(parent_task_id=t.id) == []
    assert await repo.list_tasks_by_root(t.id) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_user_cancel_still_fails(repo: Repository) -> None:
    """非关停的用户取消仍写 FAILED / CANCEL_ERROR."""
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05)
    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "USERCANCEL"})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    assert await worker.cancel_task(t.id)
    await recv(worker, 1)
    await stop_worker(worker)
    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.error == CANCEL_ERROR


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_system_cancel_writes_system_error(repo: Repository) -> None:
    """(fork) 带系统文案取消运行中的任务: 落库的是「已由系统取消（原因）」."""
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05)
    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "SYSCANCEL"})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    assert await worker.cancel_task(t.id, "已由系统取消（测试）")
    await recv(worker, 1)
    await stop_worker(worker)
    fetched = await repo.get_task(t.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.FAILED
    assert fetched.error == "已由系统取消（测试）"


class TimedHandler(TaskHandler):
    payload_type = dict

    def __init__(self) -> None:
        self.starts: list[float] = []

    async def handle(self, payload: dict):
        self.starts.append(time.monotonic())
        return TaskResult(success=True, result={})


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_start_interval_zero_does_not_wait(repo: Repository) -> None:
    """start_interval=0 (默认): 连续认领不等待."""
    handler = TimedHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=60.0)
    for i in range(3):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    t0 = time.monotonic()
    worker.start()
    await recv(worker, 3)
    elapsed = time.monotonic() - t0
    await stop_worker(worker)
    assert elapsed < LOAD_TOLERANT_TIMEOUT  # 远小于 poll_interval: 没有额外等待


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_start_interval_spaces_claims(repo: Repository) -> None:
    """start_interval>0: 相邻两次启动至少相隔该秒数."""
    handler = TimedHandler()
    interval = 0.3
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, start_interval=interval)
    for i in range(3):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    begin = time.monotonic()
    worker.start()
    await recv(worker, 3)
    await stop_worker(worker)
    assert len(handler.starts) == 3
    # 对开始时刻比: 前一个启动得晚时相邻间隔会变短, 偏移只会变大
    assert all(at - begin >= i * interval - 1e-6 for i, at in enumerate(handler.starts)), handler.starts


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_retire_interrupts_start_interval(repo: Repository) -> None:
    """间隔等待中 retire 立即返回, 不必等满."""
    handler = TimedHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, start_interval=30)
    for i in range(2):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    worker.start()
    await recv(worker, 1)  # 第一个已启动, 主循环进入 30s 等待
    await asyncio.sleep(0.1)
    worker.retire()
    t0 = time.monotonic()
    await asyncio.wait_for(worker.wait_stopped(), timeout=3)
    assert time.monotonic() - t0 < 2
    await worker.shutdown_active()
    assert len(handler.starts) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_start_interval_not_counted_while_paused(repo: Repository) -> None:
    """暂停期间不累计间隔: 恢复后仍要等满剩余时间."""
    handler = TimedHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05, start_interval=0.6)
    for i in range(2):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    worker.start()
    await recv(worker, 1)
    worker.set_paused(True)
    await asyncio.sleep(0.8)  # 若累计, 间隔早已过完
    assert len(handler.starts) == 1
    worker.set_paused(False)
    await recv(worker, 1)
    await stop_worker(worker)
    assert handler.starts[1] - handler.starts[0] >= 1.2  # 暂停 0.8s 不计入, 总间隔约 0.8 + 0.6


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_shutdown_keeps_requeueable_task_running(repo: Repository) -> None:
    """关停取消可安全重跑的任务时不标失败: 保持 RUNNING, 由关停清扫放回队列."""
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.REFRESH: handler}, poll_interval=0.05, shutdown_timeout=0)
    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)

    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()

    fetched = await repo.get_task(t.id)
    assert fetched is not None and fetched.status == TaskStatus.RUNNING and fetched.error is None
    assert await repo.recover_interrupted_tasks(worker_module.REQUEUE_ON_SHUTDOWN) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("task_type", [TaskType.ORGANIZE, TaskType.DELETE])
async def test_worker_shutdown_reports_interruption_not_user_cancel(repo: Repository, task_type: TaskType) -> None:
    """(fork) 停机打断不能重跑的任务: 写「应用关闭」和做到哪一步, 不冒充用户取消; 整理不放回队列."""
    handler = ProgressThenBlockHandler()
    worker = AsyncWorker(repo=repo, handlers={task_type: handler}, poll_interval=0.05, shutdown_timeout=0)
    t = await repo.create_task(task_type, payload={"library_id": 1})
    assert t.id is not None
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)

    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()

    fetched = await repo.get_task(t.id)
    assert fetched is not None and fetched.status == TaskStatus.FAILED
    assert fetched.error == f"{worker_module.SHUTDOWN_ERROR} (停在第 1/10 项, 开始)"


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_external_active_counts_toward_concurrency(repo: Repository) -> None:
    """重建期间退役 worker 仍在跑的任务计入新 worker 的并发上限."""
    handler = BlockingHandler()
    external = [2]
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: handler},
        concurrency=2,
        poll_interval=0.02,
        external_active=lambda: external[0],
    )
    t = await repo.create_task(TaskType.SCRAPE, payload={"number": "CAP-1"})
    assert t.id is not None
    worker.start()
    await asyncio.sleep(0.3)
    assert not handler.started.is_set()
    assert worker.active_count == 0

    external[0] = 1
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    handler.release.set()
    worker.retire()
    await worker.drain()


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_records_error_kind_on_failure(repo: Repository) -> None:  # (fork)
    """处理器给了失败原因类别 (对象已不存在等) 时, 随失败任务落进 result, 任务页据此不给重试."""

    class MissingTargetHandler(TaskHandler):
        def __init__(self):
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict):
            return TaskResult(success=False, error="演员 1 不存在", error_kind=TaskErrorKind.TARGET_MISSING)

    worker = AsyncWorker(repo=repo, handlers={TaskType.REFRESH: MissingTargetHandler()}, poll_interval=0.05)
    t = await repo.create_task(TaskType.REFRESH, payload={"library_id": 1})
    assert t.id is not None
    worker.start()
    await recv(worker, 1)
    await stop_worker(worker)

    fetched = await repo.get_task(t.id)
    assert fetched is not None and fetched.status == TaskStatus.FAILED
    assert fetched.result == {RESULT_ERROR_KIND_KEY: "target_missing"}


def test_requeue_whitelist_has_a_reason_per_type_and_excludes_file_mutating_types() -> None:
    """重启后放回队列的白名单: 每个类型写明理由; 会动文件又没有逐步记账、重跑会重复写的类型一律不在内."""
    reasons = worker_module.REQUEUE_REASONS
    assert tuple(reasons) == worker_module.REQUEUE_ON_SHUTDOWN
    assert all(reason.strip() for reason in reasons.values())
    assert {
        TaskType.SERIES_REFRESH,
        TaskType.REFRESH,
        TaskType.PERFORMER_FLAG_RECOMPUTE,
        TaskType.SEMANTIC_BENCHMARK,
    } <= set(reasons)
    # 逐片刮削不计被中断次数 (重启脚本本身就是强杀), 其余白名单类型计
    assert set(worker_module.RESTART_COUNTED) == set(reasons) - {TaskType.SCRAPE, TaskType.ACTOR_SCRAPE}
    for mutating in (
        TaskType.POSTER_UPSCALE,
        TaskType.UPSCALE,
        TaskType.DELETE,
        TaskType.DISCARD,
        TaskType.JAVLIBRARY_SYNC,
        TaskType.FORUM_SEARCH,
        TaskType.ACTOR_PUSH,
        TaskType.FILE_MARKS,
    ):
        assert mutating not in reasons


@pytest.mark.asyncio(loop_scope="function")
async def test_restart_requeues_series_refresh_but_fails_poster_upscale(repo: Repository) -> None:
    refresh = await repo.create_task(TaskType.SERIES_REFRESH, payload={})
    upscale = await repo.create_task(TaskType.POSTER_UPSCALE, payload={})
    for task in (refresh, upscale):
        assert task.id is not None
    async with repo._write_session() as session:  # 模拟被强杀时留下的 RUNNING
        for task in (refresh, upscale):
            row = await session.get(type(task), task.id)
            assert row is not None
            row.status = TaskStatus.RUNNING
            session.add(row)
        await session.commit()

    assert await repo.recover_interrupted_tasks(worker_module.REQUEUE_ON_SHUTDOWN) == (1, 1)
    assert refresh.id is not None and upscale.id is not None
    after_refresh, after_upscale = await repo.get_task(refresh.id), await repo.get_task(upscale.id)
    assert after_refresh is not None and after_refresh.status == TaskStatus.QUEUED
    assert after_upscale is not None and after_upscale.status == TaskStatus.FAILED


class ProgressThenBlockHandler(BlockingHandler):
    async def handle(self, payload: dict):
        self.started.set()
        await self.report_progress(1, 10, "开始")
        await self.release.wait()
        return TaskResult(success=True, result={})


async def _set_retries(repo: Repository, task_id: int, retries: int) -> None:
    async with repo._write_session() as session:
        row = await session.get(Task, task_id)
        assert row is not None
        row.retries = retries
        session.add(row)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupt_count_resets_once_task_survives_grace(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B8: 计数类型的任务撑过宽限期, 累计的被中断次数清零; 没撑过 (一跑就崩) 则保留."""
    monkeypatch.setattr(worker_module, "INTERRUPT_GRACE_SECONDS", 0.2)
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.REFRESH: handler}, poll_interval=0.02, shutdown_timeout=0)
    t = await repo.create_task(TaskType.REFRESH, payload={})
    assert t.id is not None
    await _set_retries(repo, t.id, 2)
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    row = await repo.get_task(t.id)
    assert row is not None and row.retries == 2  # 还没撑过宽限期
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await repo.get_task(t.id)).retries != 0:  # type: ignore[union-attr]
            await asyncio.sleep(0.05)
    handler.release.set()
    await recv(worker, 1)
    await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupt_count_clear_is_retried_after_failure(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清次数那一下库忙: 下一个宽限期再试, 不是这次运行就此放弃."""
    monkeypatch.setattr(worker_module, "INTERRUPT_GRACE_SECONDS", 0.05)
    real_clear = repo.clear_interrupt_count
    calls: list[int] = []

    async def flaky(task_id: int) -> bool:
        calls.append(task_id)
        if len(calls) == 1:
            raise OSError("database is locked")
        return await real_clear(task_id)

    monkeypatch.setattr(repo, "clear_interrupt_count", flaky)
    handler = BlockingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.REFRESH: handler}, poll_interval=0.02, shutdown_timeout=0)
    t = await repo.create_task(TaskType.REFRESH, payload={})
    assert t.id is not None
    await _set_retries(repo, t.id, 2)
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await repo.get_task(t.id)).retries != 0:  # type: ignore[union-attr]
            await asyncio.sleep(0.05)
    assert len(calls) == 2
    handler.release.set()
    await recv(worker, 1)
    await stop_worker(worker)


class ZeroProgressHandler(BlockingHandler):
    async def handle(self, payload: dict):
        self.started.set()
        await self.report_progress(0, 10, "还没开始")
        await self.release.wait()
        return TaskResult(success=True, result={})


@pytest.mark.asyncio(loop_scope="function")
async def test_zero_progress_does_not_reset_interrupt_count(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """B8: 一开始就报 0 进度不算有进展, 累计次数不清零; 这样一跑就崩的任务 3 次后标失败."""
    monkeypatch.setattr(worker_module, "INTERRUPT_GRACE_SECONDS", 3600.0)
    handler = ZeroProgressHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.REFRESH: handler}, poll_interval=0.02, shutdown_timeout=0)
    t = await repo.create_task(TaskType.REFRESH, payload={})
    assert t.id is not None
    await _set_retries(repo, t.id, 2)
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    await asyncio.sleep(0.3)
    assert (await repo.get_task(t.id)).retries == 2  # type: ignore[union-attr]
    handler.release.set()
    await recv(worker, 1)
    await stop_worker(worker)
    # 第三次崩溃: 次数累计到 3, 标失败
    await _set_retries(repo, t.id, 2)
    async with repo._write_session() as session:
        row = await session.get(Task, t.id)
        assert row is not None
        row.status = TaskStatus.RUNNING
        session.add(row)
        await session.commit()
    await repo.recover_interrupted_tasks(
        (TaskType.REFRESH,), count_types=(TaskType.REFRESH,), max_interrupts=3, grace_seconds=120
    )
    failed = await repo.get_task(t.id)
    assert failed is not None and failed.status == TaskStatus.FAILED


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupt_count_resets_on_progress(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """B8: 任务有了进度就清零 (不必等满宽限期); 非计数类型 (SCRAPE) 的 retries 不动."""
    monkeypatch.setattr(worker_module, "INTERRUPT_GRACE_SECONDS", 3600.0)
    handler = ProgressThenBlockHandler()
    scrape = BlockingHandler()
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.REFRESH: handler, TaskType.SCRAPE: scrape},
        concurrency=2,
        poll_interval=0.02,
        shutdown_timeout=0,
    )
    t = await repo.create_task(TaskType.REFRESH, payload={})
    s = await repo.create_task(TaskType.SCRAPE, payload={})
    assert t.id is not None and s.id is not None
    await _set_retries(repo, t.id, 2)
    await _set_retries(repo, s.id, 2)
    worker.start()
    await asyncio.wait_for(handler.started.wait(), timeout=5)
    await asyncio.wait_for(scrape.started.wait(), timeout=5)
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while (await repo.get_task(t.id)).retries != 0:  # type: ignore[union-attr]
            await asyncio.sleep(0.05)
    assert (await repo.get_task(s.id)).retries == 2  # type: ignore[union-attr]
    handler.release.set()
    scrape.release.set()
    await recv(worker, 2)
    await stop_worker(worker)
