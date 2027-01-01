"""(fork) 离线刮削的单独通道: 不等启动间隔、不推迟联网任务、另有并发上限; 暂停 / held / 互斥组 / 类型上限 / 公平分配照旧.

时序只断言下限与先后, 并发数用闸门式处理器判定.
"""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.db.models import Task, TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.offline_lane import OfflineLane
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT, record_claims
from tests.scheduler.test_worker import recv, stop_worker

pytestmark = pytest.mark.asyncio(loop_scope="function")

INTERVAL = 0.4
NEVER = 30.0  # 测试期间不会满的启动间隔
OFF = {"k": "off", "offline": True}
ON = {"k": "on"}


class _Gate(TaskHandler):
    """按载荷的 ``k`` 计数, 卡在闸门上直到 ``release`` 置位; 记下开始时的顺序与 ``probe()``."""

    payload_type = dict

    def __init__(self, probe: Callable[[], float] = lambda: 0.0) -> None:
        self.now: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.started: list[tuple[str, float, float]] = []
        self.release = asyncio.Event()
        self.probe = probe

    async def handle(self, payload: dict):
        key = payload["k"]
        self.started.append((key, time.monotonic(), self.probe()))
        self.now[key] = self.now.get(key, 0) + 1
        self.peak[key] = max(self.peak.get(key, 0), self.now[key])
        try:
            await self.release.wait()
        finally:
            self.now[key] -= 1
        return TaskResult(success=True, result={})

    def running(self) -> dict[str, int]:
        return {k: n for k, n in self.now.items() if n}


def _config(tmp_path: Path, **worker: object) -> ConfigManager:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"held_types": [], **(worker or {})}})  # 新装默认扣住整理 (D-01), 这里的用例要它能认领
    return config


def _worker(
    repo: Repository, config: ConfigManager, gate: _Gate, *, start_interval: float = 0.0, poll_interval: float = 0.05
) -> AsyncWorker:
    types = (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE, TaskType.ORGANIZE, TaskType.FACET_NAMES_SYNC, TaskType.FACET_DEDUP)
    return AsyncWorker(
        repo=repo,
        handlers=dict.fromkeys(types, gate),
        concurrency=10,
        poll_interval=poll_interval,
        start_interval=start_interval,
        get_hot=lambda: config.hot,
    )


async def _queue(repo: Repository, task_type: TaskType, payload: dict, count: int = 1, priority: int = 0) -> None:
    for _ in range(count):
        await repo.create_task(task_type, payload, priority=priority)


async def _settled(gate: _Gate, expected: dict[str, int]) -> None:
    """等在跑的个数到 ``expected``, 再停一会确认没有多领."""
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while gate.running() != expected:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.3)
    assert gate.running() == expected


async def _finish(worker: AsyncWorker, gate: _Gate) -> None:
    gate.release.set()
    await stop_worker(worker)


async def test_offline_skips_interval_and_does_not_delay_online(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = record_claims(repo, monkeypatch)
    config = _config(tmp_path)
    gate = _Gate()
    worker = _worker(repo, config, gate, start_interval=2.0)
    gate.probe = lambda: worker._next_claim_at
    gate.release.set()
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.SCRAPE, OFF, 3)
    await _queue(repo, TaskType.SCRAPE, ON)
    worker.start()
    await recv(worker, 5)
    await stop_worker(worker)
    assert [k for k, _, _ in gate.started] == ["on", "off", "off", "off", "on"]
    first, *offline, _second = gate.started
    at = [when for _, when in claims]
    assert at[-1] - at[0] >= 2.0 * 0.9  # 联网照旧等间隔
    assert at[-2] - at[0] < 2.0  # 离线不等
    assert all(p == first[2] for _, _, p in offline)  # 认领离线不重新计时


async def test_offline_claim_does_not_start_an_interval(repo: Repository, tmp_path: Path) -> None:
    gate = _Gate()
    worker = _worker(repo, _config(tmp_path), gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, OFF, 2)
    await _queue(repo, TaskType.SCRAPE, ON)
    worker.start()
    await _settled(gate, {"off": 2, "on": 1})
    await _finish(worker, gate)


@pytest.mark.parametrize(
    ("start_interval", "expected"),
    [
        (0.0, {"off": 2, "on": 3, "org": 1}),  # 离线满了, 别的继续认领
        (NEVER, {"off": 2, "on": 1}),  # 间隔中: 只有第一个联网任务与上限内的离线
    ],
)
async def test_offline_cap_skips_offline_and_claims_others(
    repo: Repository, tmp_path: Path, start_interval: float, expected: dict[str, int]
) -> None:
    gate = _Gate()
    worker = _worker(repo, _config(tmp_path, offline_scrape_concurrency=2), gate, start_interval=start_interval)
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.SCRAPE, OFF, 5)
    await _queue(repo, TaskType.SCRAPE, ON, 2)
    await _queue(repo, TaskType.ORGANIZE, {"k": "org"})
    worker.start()
    await _settled(gate, expected)
    await _finish(worker, gate)


async def test_offline_default_cap_is_eight(repo: Repository, tmp_path: Path) -> None:
    gate = _Gate()
    worker = _worker(repo, _config(tmp_path), gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, OFF, 10)
    worker.start()
    await _settled(gate, {"off": 8})
    await _finish(worker, gate)
    assert gate.peak == {"off": 8}


async def test_offline_cap_hot_change_applies(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, offline_scrape_concurrency=1)
    gate = _Gate()
    worker = _worker(repo, config, gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, OFF, 4)
    worker.start()
    await _settled(gate, {"off": 1})
    config.update({"worker": {"offline_scrape_concurrency": 3}})
    await _settled(gate, {"off": 3})
    await _finish(worker, gate)


class _Outcomes(TaskHandler):
    """按载荷的 ``k``: ``hang`` 一直不结束 (等取消), ``boom`` 抛错, 其余成功."""

    payload_type = dict

    def __init__(self) -> None:
        self.hanging = asyncio.Event()

    async def handle(self, payload: dict):
        if payload["k"] == "hang":
            self.hanging.set()
            await asyncio.Event().wait()
        if payload["k"] == "boom":
            raise RuntimeError("boom")
        return TaskResult(success=True, result={})


async def test_offline_slot_is_returned_after_success_error_and_cancel(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, offline_scrape_concurrency=2)
    handler = _Outcomes()
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.SCRAPE: handler}, concurrency=10, poll_interval=0.05, get_hot=lambda: config.hot
    )
    hang = await repo.create_task(TaskType.SCRAPE, {"k": "hang", "offline": True})
    assert hang.id is not None
    for key in ("boom", "ok", "ok", "ok"):
        await repo.create_task(TaskType.SCRAPE, {"k": key, "offline": True})
    worker.start()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        await handler.hanging.wait()
    assert await worker.cancel_task(hang.id)
    await recv(worker, 5)  # 名额不还的话, 第三个起就领不到了
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while worker._offline.running:
            await asyncio.sleep(0.01)
    await stop_worker(worker)


async def test_online_claimed_when_interval_ends_while_offline_is_full(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = record_claims(repo, monkeypatch)
    config = _config(tmp_path, offline_scrape_concurrency=1)
    gate = _Gate()
    # poll_interval 很长: 只能靠「间隔到点」醒来
    worker = _worker(repo, config, gate, start_interval=1.5, poll_interval=10.0)
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.SCRAPE, OFF, 2)
    worker.start()
    await _settled(gate, {"on": 1, "off": 1})
    await _queue(repo, TaskType.SCRAPE, {"k": "vip"}, priority=10)
    await _settled(gate, {"on": 1, "off": 1, "vip": 1})
    at = {task.payload["k"]: when for task, when in claims}
    assert 1.5 * 0.9 <= at["vip"] - at["on"] < 8.0
    await _finish(worker, gate)


async def test_no_claim_query_while_every_type_is_excluded(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, offline_scrape_concurrency=1)
    gate = _Gate()
    worker = _worker(repo, config, gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.SCRAPE, OFF, 2)
    worker.start()
    await _settled(gate, {"on": 1, "off": 1})  # 间隔未满且离线占满
    queries = 0
    claim = repo.claim_next_task

    async def counting(*args: Any, **kwargs: Any) -> Task | None:
        nonlocal queries
        queries += 1
        return await claim(*args, **kwargs)

    monkeypatch.setattr(repo, "claim_next_task", counting)
    await asyncio.sleep(0.4)  # 好几个 poll_interval
    assert queries == 0
    config.update({"worker": {"offline_scrape_concurrency": 2}})  # 设置改动照样生效
    await _settled(gate, {"on": 1, "off": 2})
    assert queries > 0
    await _finish(worker, gate)


async def test_type_concurrency_counts_online_and_offline_together(repo: Repository, tmp_path: Path) -> None:
    gate = _Gate()
    worker = _worker(repo, _config(tmp_path, type_concurrency={"scrape": 2}), gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.SCRAPE, OFF, 4)
    worker.start()
    await _settled(gate, {"on": 1, "off": 1})
    await _finish(worker, gate)


@pytest.mark.parametrize("block", ["held", "paused"])
async def test_held_and_paused_still_block_offline(repo: Repository, tmp_path: Path, block: str) -> None:
    config = _config(tmp_path, held_types=["scrape"] if block == "held" else [])
    gate = _Gate()
    worker = _worker(repo, config, gate, start_interval=NEVER)
    if block == "paused":
        worker.set_paused(True)
    await _queue(repo, TaskType.SCRAPE, OFF, 2)
    worker.start()
    await asyncio.sleep(0.4)
    assert gate.started == []
    if block == "held":
        config.update({"worker": {"held_types": []}})
    else:
        worker.set_paused(False)
    await _settled(gate, {"off": 2})
    await _finish(worker, gate)


async def test_exclusive_groups_still_apply_beside_offline(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, start_interval_exempt_types=["facet_names_sync", "facet_dedup"])
    gate = _Gate()
    worker = _worker(repo, config, gate, start_interval=NEVER)
    await _queue(repo, TaskType.SCRAPE, ON)
    await _queue(repo, TaskType.FACET_NAMES_SYNC, {"k": "sync"})
    await _queue(repo, TaskType.FACET_DEDUP, {"k": "dedup"})
    await _queue(repo, TaskType.SCRAPE, OFF, 2)
    worker.start()
    await _settled(gate, {"on": 1, "sync": 1, "off": 2})
    await _finish(worker, gate)


async def test_fair_share_still_reserves_a_slot(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, concurrency=3, fair_share_slots=1)
    gate = _Gate()
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: gate, TaskType.ACTOR_SCRAPE: gate},
        concurrency=3,
        poll_interval=0.05,
        get_hot=lambda: config.hot,
    )
    await _queue(repo, TaskType.SCRAPE, OFF, 4)
    await _queue(repo, TaskType.ACTOR_SCRAPE, {"k": "actor"}, priority=-1)
    worker.start()
    await _settled(gate, {"off": 2, "actor": 1})
    await _finish(worker, gate)


@pytest.mark.parametrize(
    ("skip_offline", "skip_online", "expected"),
    [
        (False, False, ["offline", "online", "explicit-false", "organize"]),
        (True, False, ["online", "explicit-false", "organize"]),
        (False, True, ["offline", "organize"]),
        (True, True, ["organize"]),
    ],
)
async def test_claim_filters_by_payload(
    repo: Repository, skip_offline: bool, skip_online: bool, expected: list[str]
) -> None:
    await _queue(repo, TaskType.SCRAPE, {"k": "offline", "offline": True})
    await _queue(repo, TaskType.SCRAPE, {"k": "online"})
    await _queue(repo, TaskType.SCRAPE, {"k": "explicit-false", "offline": False})
    await _queue(repo, TaskType.ORGANIZE, {"k": "organize", "offline": True})  # 只认刮削
    claimed: list[str] = []
    while (
        task := await repo.claim_next_task(skip_offline_scrapes=skip_offline, skip_online_scrapes=skip_online)
    ) is not None:
        claimed.append(task.payload["k"])
    assert claimed == expected


@pytest.mark.parametrize(
    ("running", "cap", "waiting", "exempt", "scrape_excluded", "filters"),
    [
        (0, 2, False, (), False, {}),
        (2, 2, False, (), False, {"skip_offline_scrapes": True}),
        (3, 2, False, (), False, {"skip_offline_scrapes": True}),  # 上限调小后
        (2, None, False, (), False, {}),
        (0, 2, True, (), False, {"skip_online_scrapes": True}),
        (2, 2, True, (), True, {}),
        (0, 2, True, (TaskType.SCRAPE,), False, {}),
        (2, 2, True, (TaskType.SCRAPE,), False, {"skip_offline_scrapes": True}),
    ],
)
async def test_lane_claim_filters(
    running: int,
    cap: int | None,
    waiting: bool,
    exempt: tuple[TaskType, ...],
    scrape_excluded: bool,
    filters: dict[str, bool],
) -> None:
    lane = OfflineLane()
    for task_id in range(running):
        lane.started(task_id)
    excluded, got = lane.claim_filters({TaskType.ORGANIZE}, cap=cap, waiting=waiting, exempt=exempt)
    assert got == filters
    assert (TaskType.SCRAPE in excluded) is scrape_excluded
    assert TaskType.ORGANIZE in excluded  # 传入的排除 (held / 互斥 / 上限) 原样保留
    assert (TaskType.REFRESH in excluded) is waiting
