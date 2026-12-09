"""worker.start_interval_exempt_types: 免限类型不等启动间隔, 受限类型仍按间隔, 且免限任务不推迟受限任务."""

import asyncio
import time
from itertools import pairwise
from pathlib import Path

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.scheduler.test_worker import recv, stop_worker

INTERVAL = 0.4


class _Timed(TaskHandler):
    payload_type = dict

    def __init__(self, log: list[tuple[str, float]], name: str) -> None:
        self.log = log
        self.name = name

    async def handle(self, payload: dict):
        self.log.append((self.name, time.monotonic()))
        return TaskResult(success=True, result={})


def _config(tmp_path: Path, exempt: list[str]) -> ConfigManager:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    if exempt:
        config.update({"worker": {"start_interval_exempt_types": exempt}})
    return config


def _worker(repo: Repository, config: ConfigManager, log: list[tuple[str, float]]) -> AsyncWorker:
    handlers = {TaskType.SCRAPE: _Timed(log, "scrape"), TaskType.ORGANIZE: _Timed(log, "organize")}
    return AsyncWorker(
        repo=repo, handlers=handlers, poll_interval=0.05, start_interval=INTERVAL, get_hot=lambda: config.hot
    )


def _times(log: list[tuple[str, float]], name: str) -> list[float]:
    return [t for n, t in log if n == name]


@pytest.mark.asyncio(loop_scope="function")
async def test_default_organize_still_waits_for_interval(repo: Repository, tmp_path: Path) -> None:
    log: list[tuple[str, float]] = []
    worker = _worker(repo, _config(tmp_path, []), log)
    for _ in range(3):
        await repo.create_task(TaskType.ORGANIZE, {})
    worker.start()
    await recv(worker, 3)
    await stop_worker(worker)
    org = _times(log, "organize")
    assert all(b - a >= INTERVAL * 0.9 for a, b in pairwise(org)), org


@pytest.mark.asyncio(loop_scope="function")
async def test_exempt_type_claimed_without_waiting_scrape_keeps_interval(repo: Repository, tmp_path: Path) -> None:
    log: list[tuple[str, float]] = []
    worker = _worker(repo, _config(tmp_path, ["organize"]), log)
    # 队列顺序: 刮削, 4 个整理, 刮削, 刮削
    await repo.create_task(TaskType.SCRAPE, {})
    for _ in range(4):
        await repo.create_task(TaskType.ORGANIZE, {})
    await repo.create_task(TaskType.SCRAPE, {})
    await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    await recv(worker, 7)
    await stop_worker(worker)
    org = _times(log, "organize")
    scrape = _times(log, "scrape")
    assert len(org) == 4 and len(scrape) == 3
    # 整理连续领取, 总跨度远小于一个间隔
    assert org[-1] - org[0] < INTERVAL * 0.5, org
    # 刮削之间仍按间隔 (整理既不计时, 也不推迟)
    assert all(b - a >= INTERVAL * 0.9 for a, b in pairwise(scrape)), scrape
    # 第一个刮削之后的间隔内整理就已领完
    assert org[-1] < scrape[1]


class _Slow(TaskHandler):
    """记录同时在跑的个数; 每个任务停留 ``hold`` 秒."""

    payload_type = dict

    def __init__(self, state: dict[str, int], hold: float) -> None:
        self.state = state
        self.hold = hold

    async def handle(self, payload: dict):
        self.state["now"] += 1
        self.state["peak"] = max(self.state["peak"], self.state["now"])
        try:
            await asyncio.sleep(self.hold)
        finally:
            self.state["now"] -= 1
        return TaskResult(success=True, result={})


@pytest.mark.asyncio(loop_scope="function")
async def test_type_concurrency_caps_one_type_but_not_others(repo: Repository, tmp_path: Path) -> None:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"type_concurrency": {"organize": 2}}})
    org = {"now": 0, "peak": 0}
    scr = {"now": 0, "peak": 0}
    handlers = {TaskType.ORGANIZE: _Slow(org, 0.3), TaskType.SCRAPE: _Slow(scr, 0.3)}
    worker = AsyncWorker(repo=repo, handlers=handlers, concurrency=10, poll_interval=0.05, get_hot=lambda: config.hot)
    for _ in range(6):
        await repo.create_task(TaskType.ORGANIZE, {})
    for _ in range(4):
        await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    await recv(worker, 10)
    await stop_worker(worker)
    assert org["peak"] == 2, org
    # 整理被卡在上限时, 刮削照样能并发领取, 不被排在前面的整理堵住
    assert scr["peak"] == 4, scr


@pytest.mark.asyncio(loop_scope="function")
async def test_type_concurrency_hot_change_applies_on_next_claim(repo: Repository, tmp_path: Path) -> None:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"type_concurrency": {"organize": 1}}})
    org = {"now": 0, "peak": 0}
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ORGANIZE: _Slow(org, 0.2)},
        concurrency=10,
        poll_interval=0.05,
        get_hot=lambda: config.hot,
    )
    for _ in range(3):
        await repo.create_task(TaskType.ORGANIZE, {})
    worker.start()
    await recv(worker, 3)
    assert org["peak"] == 1, org
    config.update({"worker": {"type_concurrency": {}}})
    for _ in range(4):
        await repo.create_task(TaskType.ORGANIZE, {})
    await recv(worker, 4)
    await stop_worker(worker)
    assert org["peak"] == 4, org


@pytest.mark.asyncio(loop_scope="function")
async def test_exempt_claim_miss_does_not_delay_restricted_beyond_interval(repo: Repository, tmp_path: Path) -> None:
    """只有受限类型在排队时, 间隔一满就领下一个, 不额外多等一个 poll_interval."""
    log: list[tuple[str, float]] = []
    config = _config(tmp_path, ["organize"])
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: _Timed(log, "scrape"), TaskType.ORGANIZE: _Timed(log, "organize")},
        poll_interval=2.0,
        start_interval=INTERVAL,
        get_hot=lambda: config.hot,
    )
    for _ in range(3):
        await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    await recv(worker, 3)
    await stop_worker(worker)
    scrape = _times(log, "scrape")
    assert all(INTERVAL * 0.9 <= b - a < INTERVAL + 0.5 for a, b in pairwise(scrape)), scrape


@pytest.mark.asyncio(loop_scope="function")
async def test_task_done_wakes_loop_instead_of_waiting_poll_interval(repo: Repository, tmp_path: Path) -> None:
    """类型上限卡住时, 前一个结束就立刻领下一个, 不空等 poll_interval."""
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"type_concurrency": {"organize": 1}}})
    org = {"now": 0, "peak": 0}
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ORGANIZE: _Slow(org, 0.05)},
        concurrency=10,
        poll_interval=5.0,
        get_hot=lambda: config.hot,
    )
    for _ in range(3):
        await repo.create_task(TaskType.ORGANIZE, {})
    started = time.monotonic()
    worker.start()
    await recv(worker, 3)
    elapsed = time.monotonic() - started
    await stop_worker(worker)
    assert org["peak"] == 1, org
    assert elapsed < 2.5, elapsed
