"""(fork) 工作位软让位 (``scheduler/slot_park``): 第三段全在限速排队的任务让出名额, 有请求开始就收回."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate import aggregate
from amane.concurrency import slot_lease
from amane.concurrency.slot_lease import ParkWhenQueued, SlotLease, bind_lease, current_lease
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.queue_clock import QueueClock, current_queue_clock
from amane.db.models import TaskType
from amane.enums import MetadataField
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.slot_park import ParkRegistry
from amane.scheduler.worker import AsyncWorker
from tests.aggregate.test_engine import MockCrawler

if TYPE_CHECKING:
    from amane.db.repository import Repository

FAST = 0.05  # 测试里的 park_after


# ---------------------------------------------------------------- 登记表 / 租约


def test_registry_caps_and_notifies() -> None:
    changes: list[int] = []
    reg = ParkRegistry(2, on_change=lambda: changes.append(1))
    assert reg.park(1) and reg.park(2) and reg.count == 2
    assert not reg.park(3)  # 达到上限拒绝
    assert reg.park(1)  # 已让位的重复让位幂等
    assert len(changes) == 2
    assert reg.unpark(1) and not reg.unpark(1) and reg.count == 1
    reg.release(2)
    assert reg.count == 0 and len(changes) == 4


def test_registry_with_zero_max_never_parks() -> None:
    assert not ParkRegistry(0).park(1)


def test_lease_is_idempotent_and_respects_the_cap() -> None:
    reg = ParkRegistry(1)
    a, b = SlotLease(1, reg), SlotLease(2, reg)
    assert a.park() and a.park() and reg.count == 1
    assert not b.park() and not b.parked
    a.unpark()
    a.unpark()
    assert reg.count == 0 and b.park()


def test_bind_lease_is_scoped() -> None:
    lease = SlotLease(1, ParkRegistry(1))
    assert current_lease() is None
    with bind_lease(lease):
        assert current_lease() is lease
    assert current_lease() is None


# ---------------------------------------------------------------- ParkWhenQueued


async def _settle(seconds: float = FAST * 3) -> None:
    await asyncio.sleep(seconds)


@pytest.mark.asyncio
async def test_parks_only_after_everything_queued_for_park_after() -> None:
    lease = SlotLease(1, ParkRegistry(1))
    a, b = QueueClock(), QueueClock()
    tracker = ParkWhenQueued({"a": a, "b": b}, lease, park_after=FAST)
    a.begin()
    await _settle()
    assert not lease.parked  # b 没在排队 (正在真正请求)
    b.begin()
    await asyncio.sleep(FAST / 5)
    assert not lease.parked  # 全部在排队但还没满 park_after
    await _settle()
    assert lease.parked
    a.end()  # 任一开始真正请求: 立即收回
    assert not lease.parked
    a.begin()
    await _settle()
    assert lease.parked
    tracker.close()
    assert not lease.parked


@pytest.mark.asyncio
async def test_short_queueing_never_parks() -> None:
    lease = SlotLease(1, ParkRegistry(1))
    clock = QueueClock()
    tracker = ParkWhenQueued({"a": clock}, lease, park_after=FAST)
    clock.begin()
    await asyncio.sleep(FAST / 3)
    clock.end()
    await _settle()
    assert not lease.parked
    tracker.close()


@pytest.mark.asyncio
async def test_done_key_recomputes_with_the_rest() -> None:
    lease = SlotLease(1, ParkRegistry(1))
    a, b = QueueClock(), QueueClock()
    tracker = ParkWhenQueued({"a": a, "b": b}, lease, park_after=FAST)
    a.begin()
    await _settle()
    assert not lease.parked  # b 没排队
    tracker.done("b")  # b 取回结束: 剩下的 a 全在排队
    await _settle()
    assert lease.parked
    tracker.done("a")  # 全部结束: 收回
    assert not lease.parked
    tracker.close()


@pytest.mark.asyncio
async def test_close_always_resumes_and_stops_listening() -> None:
    lease = SlotLease(1, ParkRegistry(1))
    clock = QueueClock()
    tracker = ParkWhenQueued({"a": clock}, lease, park_after=FAST)
    clock.begin()
    await _settle()
    assert lease.parked
    tracker.close()
    assert not lease.parked and clock.listener is None
    clock.end()
    clock.begin()
    await _settle()
    assert not lease.parked


@pytest.mark.asyncio
async def test_without_a_lease_it_is_a_noop() -> None:
    clock = QueueClock()
    tracker = ParkWhenQueued({"a": clock})  # 没绑租约
    assert clock.listener is None
    clock.begin()
    await _settle()
    tracker.done("a")
    tracker.close()


@pytest.mark.asyncio
async def test_cap_reached_refuses_without_blocking() -> None:
    reg = ParkRegistry(1)
    taken = SlotLease(9, reg)
    assert taken.park()
    lease = SlotLease(1, reg)
    clock = QueueClock()
    tracker = ParkWhenQueued({"a": clock}, lease, park_after=FAST)
    clock.begin()
    await _settle()
    assert not lease.parked and reg.count == 1
    tracker.close()


@pytest.mark.asyncio
async def test_a_failing_listener_does_not_break_the_clock() -> None:
    clock = QueueClock()

    def boom(_: QueueClock) -> None:
        raise RuntimeError("x")

    clock.listener = boom
    clock.begin()
    clock.end()
    assert clock.waited() >= 0 and not clock.queueing


# ---------------------------------------------------------------- worker


class _ParkingHandler(TaskHandler):
    """进来先绑定租约取用, 再把一个 ``QueueClock`` 置为排队中 (模拟第三段在限速门前等), ``leave`` 置位后结束排队."""

    payload_type = dict

    def __init__(self) -> None:
        self.started: dict[int, asyncio.Event] = {}
        self.finish: dict[int, asyncio.Event] = {}
        self.queue_end: dict[int, asyncio.Event] = {}
        self.clocks: dict[int, QueueClock] = {}
        self.queueing = True

    def _ev(self, table: dict[int, asyncio.Event], key: int) -> asyncio.Event:
        return table.setdefault(key, asyncio.Event())

    async def handle(self, payload: dict):
        i = payload["i"]
        self._ev(self.started, i).set()
        if self.queueing:
            clock = QueueClock()
            self.clocks[i] = clock
            tracker = ParkWhenQueued({"k": clock}, park_after=FAST)
            clock.begin()
            try:
                await self._ev(self.queue_end, i).wait()
            finally:
                clock.end()
                tracker.close()
        await self._ev(self.finish, i).wait()
        return TaskResult(success=True, result={})


async def _until(cond: Any, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio(loop_scope="function")
async def test_parked_task_frees_a_slot_and_resume_blocks_further_claims(repo: Repository) -> None:
    h = _ParkingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=1)
    for i in range(3):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    worker.start()
    # 0 号排队满 park_after 让位, 1 号被认领 (占着唯一的名额, 想让位但已达上限); 2 号等着
    await _until(lambda: h._ev(h.started, 1).is_set() and worker.parked_count == 1)
    await asyncio.sleep(0.3)
    assert not h._ev(h.started, 2).is_set()
    assert worker.active_count == 2 and worker.occupied_count == 1

    # 0 号开始真正请求: 立即收回 (不阻塞), 占用数 2 暂时超出并发上限 1; 1 号随后补上让位, 占用回到 1, 仍不认领新任务
    h._ev(h.queue_end, 0).set()
    await _until(lambda: worker._parks.is_parked(1))
    await asyncio.sleep(0.3)
    assert worker.occupied_count == 1 and not h._ev(h.started, 2).is_set()
    h._ev(h.finish, 0).set()  # 0 号做完: 占用降到 0, 2 号才被认领
    await asyncio.wait_for(h._ev(h.started, 2).wait(), 5)

    for i in range(3):
        h._ev(h.queue_end, i).set()
        h._ev(h.finish, i).set()
    async with asyncio.timeout(10):
        while worker.active_count:
            await asyncio.sleep(0.02)
    assert worker.parked_count == 0
    worker.retire()
    await worker.drain()


@pytest.mark.asyncio(loop_scope="function")
async def test_max_parked_zero_behaves_like_upstream(repo: Repository) -> None:
    h = _ParkingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=0)
    for i in range(2):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    worker.start()
    await asyncio.wait_for(h._ev(h.started, 0).wait(), 5)
    await asyncio.sleep(0.4)  # 远超 park_after
    assert not h._ev(h.started, 1).is_set()  # 排队也占着名额
    assert worker.parked_count == 0 and worker.occupied_count == 1
    for i in range(2):
        h._ev(h.queue_end, i).set()
        h._ev(h.finish, i).set()
    worker.retire()
    await worker.drain()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_and_shutdown_zero_the_registry(repo: Repository) -> None:
    h = _ParkingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=2)
    t0 = await repo.create_task(TaskType.SCRAPE, payload={"i": 0})
    t1 = await repo.create_task(TaskType.SCRAPE, payload={"i": 1})
    assert t0.id is not None and t1.id is not None
    worker.start()
    await _until(lambda: worker.parked_count >= 1 and h._ev(h.started, 1).is_set())
    await _until(lambda: worker.parked_count == 2)
    assert await worker.cancel_task(t0.id)  # 让位中取消
    await _until(lambda: t0.id not in worker._active_tasks)
    assert worker.parked_count <= 1
    worker.retire()
    await worker.wait_stopped()
    await worker.shutdown_active()  # 关停: 其余的被取消
    assert worker.parked_count == 0 and worker.active_count == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_pause_only_stops_claiming_parked_task_runs_to_the_end(repo: Repository) -> None:
    h = _ParkingHandler()
    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=1)
    await repo.create_task(TaskType.SCRAPE, payload={"i": 0})
    worker.start()
    await _until(lambda: worker.parked_count == 1)
    worker.set_paused(True)
    await repo.create_task(TaskType.SCRAPE, payload={"i": 1})
    await asyncio.sleep(0.3)
    assert not h._ev(h.started, 1).is_set()  # 暂停: 让位腾出了名额也不认领
    h._ev(h.queue_end, 0).set()
    h._ev(h.finish, 0).set()  # 让位中的任务照常收回、跑完
    await _until(lambda: worker.active_count == 0)
    assert worker.parked_count == 0
    h.queueing = False
    h._ev(h.finish, 1).set()
    worker.set_paused(False)
    await asyncio.wait_for(h._ev(h.started, 1).wait(), 5)
    worker.retire()
    await worker.drain()


@pytest.mark.asyncio(loop_scope="function")
async def test_retiring_worker_counts_occupied_not_parked(repo: Repository) -> None:
    h = _ParkingHandler()
    external = [0]
    old = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=1)
    await repo.create_task(TaskType.SCRAPE, payload={"i": 0})
    old.start()
    await _until(lambda: old.parked_count == 1)
    external[0] = old.occupied_count
    assert old.active_count == 1 and external[0] == 0  # 让位中的不占名额
    new_handler = _ParkingHandler()
    new_handler.queueing = False
    new = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: new_handler},
        concurrency=1,
        poll_interval=0.02,
        external_active=lambda: old.occupied_count,
    )
    old.retire()  # 重建时旧 worker 先退役 (不再认领), 否则它自己会认领这个任务
    await old.wait_stopped()
    await repo.create_task(TaskType.SCRAPE, payload={"i": 5})
    new.start()
    await asyncio.wait_for(new_handler._ev(new_handler.started, 5).wait(), 5)  # 旧 worker 让位, 新 worker 照常认领
    new_handler._ev(new_handler.finish, 5).set()
    h._ev(h.queue_end, 0).set()
    h._ev(h.finish, 0).set()
    for w in (old, new):
        w.retire()
        await w.drain()


# ---------------------------------------------------------------- 引擎集成


@pytest.mark.asyncio
async def test_engine_third_stage_parks_while_the_fetch_waits_in_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """第三段的取回在限速门前排队 (假爬虫记排队时间): 让位, 取回开始真正请求就收回, 第三段结束必收回."""
    monkeypatch.setattr(slot_lease, "PARK_AFTER_SECONDS", FAST)
    reg = ParkRegistry(1)
    lease = SlotLease(1, reg)
    seen: list[bool] = []

    class Gated:
        async def fetch(self, query, options=None):
            clock = current_queue_clock()
            assert clock is not None
            clock.begin()  # 在限速队列里等
            await asyncio.sleep(FAST * 6)
            seen.append(lease.parked)  # 排队期间已让位
            clock.end()  # 轮到它真正请求: 收回
            seen.append(lease.parked)
            await asyncio.sleep(FAST)
            return MediaMetadata(
                number="TST-1", title="t", release="2018-08-19", runtime=148, actors=[FilmActor(name="花子")]
            )

    main = MediaMetadata(number="TST-1", title="t", release="2018-08-19", runtime=148, actors=[])
    with bind_lease(lease):
        await aggregate(
            SearchQuery("TST-1"),
            {"dmm": MockCrawler(main), "wayback_dmm": Gated()},
            {f: ["dmm"] for f in MetadataField} | {},  # type: ignore[arg-type]
            rescue_sites=frozenset({"wayback_dmm"}),
            rescue_fields={"wayback_dmm": frozenset({MetadataField.ACTORS})},
            costar_supplement=False,
        )
    assert seen == [True, False]
    assert not lease.parked and reg.count == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_parked_tasks_do_not_count_toward_the_type_cap(repo: Repository) -> None:
    """演员刮削的补抓任务在限速里排队 (让位中) 时不占本类型名额, 新的演员刮削仍能开始; 收回后照常计数."""
    worker = AsyncWorker(repo=repo, handlers={}, concurrency=4, max_parked=2)
    worker._active_types = {1: TaskType.ACTOR_SCRAPE, 2: TaskType.ACTOR_SCRAPE, 3: TaskType.SCRAPE}
    for task_id, task_type in worker._active_types.items():
        worker._parks.track(task_id, task_type)
    caps = {TaskType.ACTOR_SCRAPE: 2, TaskType.SCRAPE: 1}
    assert worker._capped_types(caps) == {TaskType.ACTOR_SCRAPE, TaskType.SCRAPE}
    assert worker._parks.park(1)
    assert worker._capped_types(caps) == {TaskType.SCRAPE}
    assert worker._parks.park(3)  # 影片刮削让位照旧计入本类型名额 (只有演员刮削的让位不占)
    assert worker._capped_types(caps) == {TaskType.SCRAPE}
    worker._parks.unpark(1)
    assert worker._capped_types(caps) == {TaskType.ACTOR_SCRAPE, TaskType.SCRAPE}


def test_actor_scrape_parks_are_limited_and_do_not_take_film_scrape_slots() -> None:
    """演员刮削让位最多 2 个, 其余被拒; 影片刮削仍有位可让."""
    reg = ParkRegistry(3)
    for task_id in (1, 2, 3):
        reg.track(task_id, TaskType.ACTOR_SCRAPE)
    reg.track(4, TaskType.SCRAPE)
    assert reg.park(1) and reg.park(2)
    assert not reg.park(3)  # 演员刮削已到 2 个
    assert reg.park(4)  # 总上限 3 还有位, 影片刮削可让
    reg.release(1)
    assert reg.park(3)
