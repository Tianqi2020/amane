"""分组计数推送的合并节流, 以及 worker 里的组继承与通知."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskGroupKind, TaskStatus, TaskType
from amane.events import EventBus, EventType, TaskGroupUpdateThrottle
from amane.handlers.protocol import FollowupTask, TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import recv, stop_worker

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Recorder(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[EventType, dict]] = []

    async def emit(self, event_type: EventType, data: dict | None = None) -> None:
        self.events.append((event_type, data or {}))

    def group_events(self) -> list[list[int]]:
        return [d["group_ids"] for t, d in self.events if t is EventType.TASK_GROUP_UPDATED]


async def _pushed(bus: _Recorder, count: int) -> None:
    """等到推送了 ``count`` 次 (窗口靠定时器, 忙机器上固定睡一会儿不一定到)."""
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while len(bus.group_events()) < count:
            await asyncio.sleep(0.01)


async def test_marks_inside_a_window_merge_into_one_event() -> None:
    bus = _Recorder()
    throttle = TaskGroupUpdateThrottle(bus, interval=0.05)
    for _ in range(200):  # 一批任务连续起止: 同一组、另一组交错登记
        throttle.mark(1)
        throttle.mark(2)
    throttle.mark(None)
    await _pushed(bus, 1)
    assert bus.group_events() == [[1, 2]]
    throttle.mark(1)
    await _pushed(bus, 2)
    assert bus.group_events() == [[1, 2], [1]]
    await throttle.aclose()


async def test_before_emit_runs_and_failure_does_not_block_the_push() -> None:
    bus = _Recorder()
    seen: list[list[int]] = []

    async def refresh(ids: list[int]) -> None:
        seen.append(ids)
        raise RuntimeError("boom")

    throttle = TaskGroupUpdateThrottle(bus, interval=0.02, before_emit=refresh)
    throttle.mark(3)
    await _pushed(bus, 1)
    assert seen == [[3]] and bus.group_events() == [[3]]
    await throttle.aclose()


async def test_aclose_flush_pushes_pending_marks_before_closing() -> None:
    bus = _Recorder()
    throttle = TaskGroupUpdateThrottle(bus, interval=5)
    throttle.mark(1)
    throttle.mark(2)
    await throttle.aclose(flush=True)
    assert bus.group_events() == [[1, 2]]
    await throttle.aclose(flush=True)  # 幂等: 没有登记时不再推送
    assert bus.group_events() == [[1, 2]]


async def test_aclose_drops_pending_marks() -> None:
    bus = _Recorder()
    throttle = TaskGroupUpdateThrottle(bus, interval=0.5)
    throttle.mark(1)
    await throttle.aclose()
    await asyncio.sleep(0.05)
    assert bus.group_events() == []


async def test_worker_pushes_group_counts_merged_and_inherits_group(repo: Repository) -> None:
    """handler 内再入队的任务沿用本任务的组; 一批任务的起止只合并推送, 不逐条推."""

    class Fanout(TaskHandler):
        def __init__(self) -> None:
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict) -> TaskResult:
            direct = await repo.create_task(TaskType.CLEANUP, {})
            return TaskResult(
                success=True,
                result={"direct": direct.id},
                followups=[FollowupTask(key="c", task_type=TaskType.SCRAPE, payload={"number": "W-1"})],
            )

    class Plain(TaskHandler):
        def __init__(self) -> None:
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict) -> TaskResult:
            return TaskResult(success=True, result={})

    bus = _Recorder()
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.REFRESH: Fanout(), TaskType.CLEANUP: Plain(), TaskType.SCRAPE: Plain()},
        poll_interval=0.02,
        event_bus=bus,
    )
    assert worker._group_updates is not None
    worker._group_updates._interval = 0.05
    group = await repo.create_task_group(TaskGroupKind.SCAN, "lib")
    root = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group.id)
    worker.start()
    await recv(worker, 3)
    await asyncio.sleep(0.3)  # 等最后一个窗口落地
    await stop_worker(worker)

    tasks = await repo.find_tasks()
    assert len(tasks) == 3
    assert {t.group_id for t in tasks} == {group.id}  # 直接入队与后继都在同一组
    assert all(t.status is TaskStatus.DONE for t in tasks)
    assert root.id in {t.id for t in tasks}
    pushed = [ids for ids in bus.group_events() if ids]
    # 三个任务起止共 6 次变化, 合并后推送远少于此, 且只含该组.
    assert pushed and len(pushed) < 6 and all(ids == [group.id] for ids in pushed)
    refreshed = await repo.get_task_group(group.id or 0)
    assert refreshed is not None and refreshed.status.value == "finished"


async def test_push_carries_pending_types_and_check_failure_does_not_block() -> None:
    """(fork) 推送带上各组还没做完的类型; 查询出错时照常推分组号."""
    bus = _Recorder()

    async def pending(ids: list[int]) -> dict[int, list[str]]:
        return {1: [], 2: ["actor_scrape"]}

    async def broken(ids: list[int]) -> dict[int, list[str]]:
        raise RuntimeError("boom")

    throttle = TaskGroupUpdateThrottle(bus, interval=0.02, pending=pending)
    throttle.mark_many([1, 2])
    await _pushed(bus, 1)
    throttle._pending_types = broken
    throttle.mark(3)
    await _pushed(bus, 2)
    assert [data for _, data in bus.events] == [
        {"group_ids": [1, 2], "pending_task_types": {"1": [], "2": ["actor_scrape"]}},
        {"group_ids": [3]},
    ]
    await throttle.aclose()


async def test_pending_types_include_retries_but_not_held(repo: Repository) -> None:
    """(fork) 排队 (含等自动再试) 与运行中的都算没做完; 等放行的类型不算."""
    group = await repo.create_task_group(TaskGroupKind.SCAN, "lib")
    gid = group.id or 0
    task = await repo.create_task(TaskType.SCRAPE, {"number": "W-1"}, group_id=gid)
    await repo.create_task(TaskType.ACTOR_SCRAPE, {}, group_id=gid)
    assert await repo.pending_task_types([gid]) == {gid: ["actor_scrape", "scrape"]}
    assert await repo.pending_task_types([gid], [TaskType.SCRAPE]) == {gid: ["actor_scrape"]}
    await repo.fail_task(task.id or 0, error="x")
    assert await repo.pending_task_types([gid]) == {gid: ["actor_scrape"]}
