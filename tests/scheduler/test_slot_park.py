"""(fork) 工作位软让位: 任务里的请求全在限速门前排队满几秒就让出名额, 有请求开始发送或不再排队就收回 (任何阶段、任何任务类型)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import structlog.testing

from amane.aggregate import aggregate
from amane.concurrency import net_activity
from amane.concurrency.net_activity import NetActivity, bind_activity, current_activity, net_sending, net_waiting
from amane.concurrency.slot_lease import SlotLease
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.queue_clock import queue_wait
from amane.db.models import TaskType
from amane.enums import MetadataField
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.net.http import RateLimiters, WebClient
from amane.scheduler.slot_park import ParkRegistry
from amane.scheduler.worker import AsyncWorker
from tests.aggregate.test_engine import MockCrawler
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

if TYPE_CHECKING:
    from amane.db.repository import Repository

FAST = 0.05  # 测试里的 park_after


@pytest.fixture(autouse=True)
def _fast_park(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 建 ``NetActivity`` 时不给 ``park_after``, 取模块常量: 测试里缩短."""
    monkeypatch.setattr(net_activity, "PARK_AFTER_SECONDS", FAST)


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


def test_lease_adds_up_the_time_it_was_parked() -> None:
    now = 100.0
    lease = SlotLease(1, ParkRegistry(1), clock=lambda: now)
    assert lease.queued_s == 0
    lease.park()
    now += 2.5
    lease.park()  # 重复让位不重新计时
    now += 0.5
    lease.unpark()
    now += 10.0
    assert lease.queued_s == 3.0
    lease.park()
    now += 1.0
    assert lease.queued_s == 4.0  # 还没收回的这一段也算


# ---------------------------------------------------------------- NetActivity


class _Timers:
    """替身事件循环的定时器: 时间只在 ``advance`` 里走. 用真实时间时机器一卡 (Windows CI), 「还没满 park_after」就会判错."""

    def __init__(self) -> None:
        self.now = 0.0
        self.pending: list[tuple[float, Any, SimpleNamespace]] = []

    def call_later(self, delay: float, callback: Any) -> SimpleNamespace:
        handle = SimpleNamespace(cancelled=False)
        handle.cancel = lambda: setattr(handle, "cancelled", True)
        self.pending.append((self.now + delay, callback, handle))
        return handle

    def advance(self, seconds: float = FAST * 3) -> None:
        """按到期先后执行这段时间里的定时回调 (含回调里新排的)."""
        end = self.now + seconds
        while due := [t for t in self.pending if t[0] <= end and not t[2].cancelled]:
            first = min(due, key=lambda t: t[0])
            self.pending.remove(first)
            self.now = first[0]
            first[1]()
        self.now = end


@pytest.fixture
def timers(monkeypatch: pytest.MonkeyPatch) -> _Timers:
    """只换掉 ``net_activity`` 模块看到的 ``asyncio`` (它只用来取事件循环排定时器)."""
    fake = _Timers()
    monkeypatch.setattr(net_activity, "asyncio", SimpleNamespace(get_running_loop=lambda: fake))
    return fake


def _tracked(cap: int = 1) -> tuple[SlotLease, NetActivity, ParkRegistry]:
    reg = ParkRegistry(cap)
    lease = SlotLease(1, reg)
    return lease, NetActivity(lease.park, lease.unpark, park_after=FAST), reg


def test_parks_only_after_all_requests_queued_for_park_after(timers: _Timers) -> None:
    lease, act, _ = _tracked()
    act.enter_wait()
    act.enter_send()  # 另一个请求在途: 不让位
    timers.advance()
    assert not lease.parked
    act.exit_send()
    timers.advance(FAST * 0.9)
    assert not lease.parked  # 全在排队但还没满 park_after
    timers.advance(FAST * 0.2)
    assert lease.parked
    act.enter_send()  # 一有请求开始发送: 立即收回
    assert not lease.parked
    act.exit_send()
    timers.advance()
    assert lease.parked
    act.exit_wait()  # 不再排队 (做本地的事): 收回
    assert not lease.parked
    act.close()


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(["wait", "sleep_short", "unwait"], id="short_wait"),
        pytest.param(["send", "sleep"], id="only_sending"),
        pytest.param(["sleep"], id="idle_without_requests"),
    ],
)
def test_never_parks_when_not_stalled_long_enough(timers: _Timers, steps: list[str]) -> None:
    lease, act, _ = _tracked()
    for step in steps:
        match step:
            case "wait":
                act.enter_wait()
            case "unwait":
                act.exit_wait()
            case "send":
                act.enter_send()
            case "sleep_short":
                timers.advance(FAST / 3)
            case "sleep":
                timers.advance()
    timers.advance()
    assert not lease.parked
    act.close()


def test_nested_waits_count_and_close_stops_everything(timers: _Timers) -> None:
    lease, act, _ = _tracked()
    act.enter_wait()
    act.enter_wait()  # 出口冷却等待套在 WebClient 的排队段里
    act.exit_wait()
    timers.advance()
    assert lease.parked and act.waiting == 1
    act.close()
    assert not lease.parked
    act.exit_wait()
    act.enter_wait()
    timers.advance()
    assert not lease.parked  # 关闭后不再让位


def test_cap_reached_retries_without_blocking(timers: _Timers) -> None:
    reg = ParkRegistry(1)
    taken = SlotLease(9, reg)
    assert taken.park()
    lease = SlotLease(1, reg)
    act = NetActivity(lease.park, lease.unpark, park_after=FAST)
    act.enter_wait()
    timers.advance()
    assert not lease.parked and reg.count == 1
    taken.unpark()  # 名额空出: 下一次重试就让位
    timers.advance()
    assert lease.parked
    act.close()


def test_failing_park_callback_does_not_break_requests(timers: _Timers) -> None:
    def boom() -> bool:
        raise RuntimeError("x")

    act = NetActivity(boom, lambda: None, park_after=FAST)
    act.enter_wait()
    timers.advance()
    act.exit_wait()
    act.close()


def test_context_managers_are_noops_without_binding() -> None:
    assert current_activity() is None
    with net_waiting(), net_sending():
        pass


def test_bound_activity_counts_through_queue_wait(timers: _Timers) -> None:
    lease, act, _ = _tracked()
    with bind_activity(act):
        assert current_activity() is act
        with queue_wait():  # 没有时间钟也计入任务的排队数
            assert act.waiting == 1
            timers.advance()
            assert lease.parked
        assert not lease.parked
    assert current_activity() is None
    act.close()


# ---------------------------------------------------------------- WebClient


class _SlowSession:
    """按调用次序记录; 每个请求在途 ``delay`` 秒."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return _StubResponse(url=url)


@pytest.mark.asyncio
async def test_webclient_marks_queue_and_send_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一主机同时只能 1 个在途: 第二个任务的请求在并发名额前排队时让位, 轮到它发送就收回; 在途的那个从不让位."""
    limiters = RateLimiters(default_rate=1000)
    limiters.set_max_concurrency("slow.example.test", 1)
    client = WebClient(limiters=limiters)
    stub_web_session(monkeypatch, client, _SlowSession(FAST * 8))
    reg = ParkRegistry(5)
    first, second = SlotLease(1, reg), SlotLease(2, reg)
    seen: dict[str, list[bool]] = {"first": [], "second": []}

    async def run(lease: SlotLease, name: str) -> None:
        with bind_activity(NetActivity(lease.park, lease.unpark, park_after=FAST)):
            await client.request("GET", f"https://slow.example.test/{name}")

    async def watch() -> None:
        for _ in range(12):
            await asyncio.sleep(FAST)
            seen["first"].append(first.parked)
            seen["second"].append(second.parked)

    t1 = asyncio.create_task(run(first, "a"))
    await asyncio.sleep(0)
    t2 = asyncio.create_task(run(second, "b"))
    await asyncio.gather(t1, t2, watch())
    assert not any(seen["first"])
    assert any(seen["second"])  # 排队期间让过位
    assert not second.parked and reg.count == 0  # 发送后收回


# ---------------------------------------------------------------- worker


class _ParkingHandler(TaskHandler):
    """进来先在限速门前排队 (``net_waiting``), ``queue_end`` 置位后结束排队, ``finish`` 置位后结束任务."""

    payload_type = dict

    def __init__(self) -> None:
        self.started: dict[int, asyncio.Event] = {}
        self.finish: dict[int, asyncio.Event] = {}
        self.queue_end: dict[int, asyncio.Event] = {}
        self.queueing = True

    def _ev(self, table: dict[int, asyncio.Event], key: int) -> asyncio.Event:
        return table.setdefault(key, asyncio.Event())

    async def handle(self, payload: dict):
        i = payload["i"]
        self._ev(self.started, i).set()
        if self.queueing:
            with net_waiting():
                await self._ev(self.queue_end, i).wait()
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

    # 0 号不再排队: 立即收回 (不阻塞), 占用数 2 暂时超出并发上限 1; 1 号随后补上让位, 占用回到 1, 仍不认领新任务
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
@pytest.mark.parametrize("max_parked", [1, 0], ids=["让过位", "没让位"])
async def test_completed_log_carries_queued_s(repo: Repository, max_parked: int) -> None:
    h = _ParkingHandler()
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=max_parked
    )
    await repo.create_task(TaskType.SCRAPE, payload={"i": 0})
    with structlog.testing.capture_logs() as logs:
        worker.start()
        await asyncio.wait_for(h._ev(h.started, 0).wait(), 5)
        if max_parked:
            await _until(lambda: worker.parked_count == 1)
            await asyncio.sleep(0.1)
        h._ev(h.queue_end, 0).set()
        h._ev(h.finish, 0).set()
        await _until(lambda: any(e["event"] == "task completed" for e in logs))
    worker.retire()
    await worker.drain()
    queued = next(e["queued_s"] for e in logs if e["event"] == "task completed")
    assert queued >= 0.05 if max_parked else queued == 0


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
    old = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=1)
    await repo.create_task(TaskType.SCRAPE, payload={"i": 0})
    old.start()
    await _until(lambda: old.parked_count == 1)
    assert old.active_count == 1 and old.occupied_count == 0  # 让位中的不占名额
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


@pytest.mark.asyncio(loop_scope="function")
async def test_every_task_type_parks_not_only_scrape(repo: Repository) -> None:
    """让位不挑任务类型: 演员刮削在 javdb 前排队同样让出名额, 不再有「演员刮削最多让 2 个」的限制."""
    h = _ParkingHandler()
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.ACTOR_SCRAPE: h}, concurrency=1, poll_interval=0.02, max_parked=10
    )
    for i in range(4):
        await repo.create_task(TaskType.ACTOR_SCRAPE, payload={"i": i})
    worker.start()
    await _until(lambda: worker.parked_count == 4)  # 4 个都让位, 并发 1 也认领了全部
    assert worker.occupied_count == 0
    for i in range(4):
        h._ev(h.queue_end, i).set()
        h._ev(h.finish, i).set()
    await _until(lambda: worker.active_count == 0)
    worker.retire()
    await worker.drain()


# ---------------------------------------------------------------- 引擎集成


def _film(actors: list[FilmActor]) -> MediaMetadata:
    return MediaMetadata(number="TST-1", title="t", release="2018-08-19", runtime=148, actors=actors)


@pytest.mark.parametrize("stage", ["main", "rescue"])
@pytest.mark.asyncio
async def test_engine_parks_while_a_fetch_waits_in_any_stage(stage: str) -> None:
    """主流程与第三段的取回在限速门前排队都让位; 排完队开始真正请求就收回, 结束后不残留."""
    reg = ParkRegistry(1)
    lease = SlotLease(1, reg)
    seen: list[bool] = []

    class Gated:
        async def fetch(self, query, options=None):
            with queue_wait():  # 在限速队列里等
                await asyncio.sleep(FAST * 6)
                seen.append(lease.parked)  # 排队期间已让位
            seen.append(lease.parked)  # 不再排队: 收回
            await asyncio.sleep(FAST)
            return _film([FilmActor(name="花子")])

    act = NetActivity(lease.park, lease.unpark, park_after=FAST)
    with bind_activity(act):
        if stage == "main":
            await aggregate(SearchQuery("TST-1"), {"dmm": Gated()}, {f: ["dmm"] for f in MetadataField})  # type: ignore[arg-type]
        else:
            await aggregate(
                SearchQuery("TST-1"),
                {"dmm": MockCrawler(_film([])), "wayback_dmm": Gated()},
                {f: ["dmm"] for f in MetadataField} | {},  # type: ignore[arg-type]
                rescue_sites=frozenset({"wayback_dmm"}),
                rescue_fields={"wayback_dmm": frozenset({MetadataField.ACTORS})},
                costar_supplement=False,
            )
    act.close()
    assert seen == [True, False]
    assert not lease.parked and reg.count == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_parked_actor_scrapes_do_not_count_toward_the_type_cap(repo: Repository) -> None:
    """演员刮削让位中不占本类型名额 (补抓排队时新演员仍能开始); 别的类型让位照旧计入本类型名额; 收回后照常计数."""
    worker = AsyncWorker(repo=repo, handlers={}, concurrency=4, max_parked=2)
    worker._active_types = {1: TaskType.ACTOR_SCRAPE, 2: TaskType.ACTOR_SCRAPE, 3: TaskType.SCRAPE}
    caps = {TaskType.ACTOR_SCRAPE: 2, TaskType.SCRAPE: 1}
    assert worker._capped_types(caps) == {TaskType.ACTOR_SCRAPE, TaskType.SCRAPE}
    assert worker._parks.park(1)
    assert worker._capped_types(caps) == {TaskType.SCRAPE}
    assert worker._parks.park(3)
    assert worker._capped_types(caps) == {TaskType.SCRAPE}
    worker._parks.unpark(1)
    assert worker._capped_types(caps) == {TaskType.ACTOR_SCRAPE, TaskType.SCRAPE}


# ---------------------------------------------------------------- 挤在同一个并发名额前 (12-18 开发版 JavLibrary 现场)


class _SlotWeb:
    """``HttpClient`` 的通道替身: 站点并发名额 1 (JavLibrary 的设置), 与真的一样只有 ``slot``."""

    def __init__(self) -> None:
        self.semaphore = __import__("amane.concurrency.priority", fromlist=["PrioritySemaphore"]).PrioritySemaphore(1)

    def slot(self, url: str) -> Any:
        return self.semaphore


@pytest.mark.asyncio
async def test_tasks_queued_for_the_site_slot_all_park_not_only_the_holder(timers: _Timers) -> None:
    """N 个任务挤在同一个站点并发名额前: 占着名额的 (在等限速许可) 让位, 排在名额后面的也要让位 —— 之前只有前者算排队, 其余 N-1 个占着工作位."""
    from amane.crawlers.http import HttpClient

    web = _SlotWeb()
    client = HttpClient(web)  # type: ignore[arg-type]
    reg = ParkRegistry(50)
    leases = [SlotLease(i, reg) for i in range(6)]
    release = asyncio.Event()

    async def run(lease: SlotLease) -> None:
        with bind_activity(NetActivity(lease.park, lease.unpark, park_after=FAST)):
            async with client._render_slot("https://www.javlibrary.com/cn/?v=x"):
                with net_waiting():  # 拿到名额后等限速许可 (0.1/s 的桶)
                    await release.wait()

    tasks = [asyncio.create_task(run(lease)) for lease in leases]
    for _ in range(20):  # 让各任务跑到各自的等待点 (只让出事件循环, 不等真实时间)
        await asyncio.sleep(0)
    timers.advance()
    assert reg.count == 6  # 全部让位 (名额后面排队的 5 个也算)
    release.set()
    await asyncio.gather(*tasks)
    assert reg.count == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_high_priority_task_is_claimed_while_many_tasks_queue_for_one_slow_bucket(repo: Repository) -> None:
    """很多只依赖同一个慢桶的任务占着工作位时, 别类的高优先级任务仍能在合理时间内被认领 (让位后工作位空出来)."""
    from amane.crawlers.http import HttpClient

    web = _SlotWeb()
    client = HttpClient(web)  # type: ignore[arg-type]
    release = asyncio.Event()
    started_high = asyncio.Event()

    class Slow(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            pass

        async def handle(self, payload: dict):
            async with client._render_slot("https://www.javlibrary.com/cn/?v=x"):
                with net_waiting():
                    await release.wait()
            return TaskResult(success=True, result={})

    class High(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            pass

        async def handle(self, payload: dict):
            started_high.set()
            return TaskResult(success=True, result={})

    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: Slow(), TaskType.REVIEW_REJUDGE: High()},
        concurrency=4,
        poll_interval=0.02,
        max_parked=200,
    )
    for i in range(40):
        await repo.create_task(TaskType.SCRAPE, payload={"i": i})
    worker.start()
    await _until(lambda: worker.parked_count >= 36)  # 4 个工作位的任务全让位 (之后又认领新的, 直到都占满)
    await repo.create_task(TaskType.REVIEW_REJUDGE, payload={"i": 0}, priority=1)
    async with asyncio.timeout(5):
        await started_high.wait()
    release.set()
    await _until(lambda: worker.active_count == 0, timeout=20)
    worker.retire()
    await worker.drain()
