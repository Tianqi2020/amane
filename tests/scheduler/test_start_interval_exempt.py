"""worker.start_interval_exempt_types / type_concurrency / 任务结束即认领.

免限类型不等启动间隔, 受限类型仍按间隔, 且免限任务不推迟受限任务; 按类型的并发上限; 任务结束立刻唤醒认领.
时序断言只用下限或宽松上限 (满负载 CI 下认领可能慢几十毫秒), 并发数用闸门式处理器判定, 不靠任务停留时长.
"""

import asyncio
import time
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.db.models import Task, TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT, record_claims
from tests.scheduler.test_worker import recv, stop_worker

INTERVAL = 0.4
LONG_INTERVAL = 2.0  # 判定「免限类型连续认领」用: 回归时跨度至少 3 个间隔, 余量足够抗负载


class _Timed(TaskHandler):
    """记录 (类型名, 开始时刻, 开始时 ``probe()`` 的值)."""

    payload_type = dict

    def __init__(
        self, log: list[tuple[str, float, float]], name: str, probe: Callable[[], float] = lambda: 0.0
    ) -> None:
        self.log = log
        self.name = name
        self.probe = probe

    async def handle(self, payload: dict):
        self.log.append((self.name, time.monotonic(), self.probe()))
        return TaskResult(success=True, result={})


class _Gate(TaskHandler):
    """进入即计数, 卡在闸门上直到 ``release`` 置位; ``peak`` 是同时在跑的最大个数."""

    payload_type = dict

    def __init__(self) -> None:
        self.now = 0
        self.peak = 0
        self.release = asyncio.Event()

    async def handle(self, payload: dict):
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await self.release.wait()
        finally:
            self.now -= 1
        return TaskResult(success=True, result={})


async def _until(cond: Callable[[], bool]) -> None:
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while not cond():
            await asyncio.sleep(0.01)


def _config(tmp_path: Path, worker: dict | None = None) -> ConfigManager:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"held_types": [], **(worker or {})}})  # 新装默认扣住整理 (D-01), 这里的用例要它能认领
    return config


def _claimed_at(claims: list[tuple[Task, float]], task_type: TaskType) -> list[float]:
    return [when for task, when in claims if task.type == task_type]


@pytest.mark.asyncio(loop_scope="function")
async def test_default_organize_still_waits_for_interval(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = record_claims(repo, monkeypatch)
    log: list[tuple[str, float, float]] = []
    config = _config(tmp_path)
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ORGANIZE: _Timed(log, "organize")},
        poll_interval=0.05,
        start_interval=INTERVAL,
        get_hot=lambda: config.hot,
    )
    for _ in range(3):
        await repo.create_task(TaskType.ORGANIZE, {})
    worker.start()
    await recv(worker, 3)
    await stop_worker(worker)
    org = _claimed_at(claims, TaskType.ORGANIZE)
    assert len(org) == 3
    assert all(b - a >= INTERVAL * 0.9 for a, b in pairwise(org)), org


@pytest.mark.asyncio(loop_scope="function")
async def test_exempt_type_claimed_without_waiting_scrape_keeps_interval(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = record_claims(repo, monkeypatch)
    log: list[tuple[str, float, float]] = []
    config = _config(tmp_path, {"start_interval_exempt_types": ["organize"]})
    worker = AsyncWorker(
        repo=repo, handlers={}, poll_interval=0.05, start_interval=LONG_INTERVAL, get_hot=lambda: config.hot
    )
    probe = lambda: worker._next_claim_at  # noqa: E731
    worker._handlers = {
        TaskType.SCRAPE: _Timed(log, "scrape", probe),
        TaskType.ORGANIZE: _Timed(log, "organize", probe),
    }
    # 队列顺序: 刮削, 4 个整理, 刮削, 刮削
    await repo.create_task(TaskType.SCRAPE, {})
    for _ in range(4):
        await repo.create_task(TaskType.ORGANIZE, {})
    await repo.create_task(TaskType.SCRAPE, {})
    await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    await recv(worker, 7)
    await stop_worker(worker)
    org = _claimed_at(claims, TaskType.ORGANIZE)
    scrape = _claimed_at(claims, TaskType.SCRAPE)
    assert len(org) == 4 and len(scrape) == 3
    # 整理在第一个刮削的间隔内就连续领完 (回归时要 4 个间隔)
    assert org[-1] - org[0] < LONG_INTERVAL, org
    assert org[-1] < scrape[1]
    # 刮削之间仍按间隔
    assert all(b - a >= LONG_INTERVAL * 0.9 for a, b in pairwise(scrape)), scrape
    # 免限类型的认领不重新计时: 整理跑的时候, 下次可认领时刻仍是第一个刮削定下的那个
    first_scrape_deadline = next(p for n, _, p in log if n == "scrape")
    assert all(p == first_scrape_deadline for n, _, p in log if n == "organize"), log


@pytest.mark.asyncio(loop_scope="function")
async def test_type_concurrency_caps_one_type_but_not_others(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, {"type_concurrency": {"organize": 2}})
    org, scr = _Gate(), _Gate()
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ORGANIZE: org, TaskType.SCRAPE: scr},
        concurrency=10,
        poll_interval=0.05,
        get_hot=lambda: config.hot,
    )
    for _ in range(6):
        await repo.create_task(TaskType.ORGANIZE, {})
    for _ in range(4):
        await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    # 整理卡在上限 2, 刮削照样全部领到, 不被排在前面的整理堵住
    await _until(lambda: org.now == 2 and scr.now == 4)
    await asyncio.sleep(0.3)  # 给多领的机会: 只做反向检查, 慢了也不会误报
    assert (org.now, scr.now) == (2, 4)
    org.release.set()
    scr.release.set()
    await recv(worker, 10)
    await stop_worker(worker)
    assert org.peak == 2, org.peak
    assert scr.peak == 4, scr.peak


@pytest.mark.asyncio(loop_scope="function")
async def test_type_concurrency_hot_change_applies_on_next_claim(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path, {"type_concurrency": {"organize": 1}})
    org = _Gate()
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.ORGANIZE: org}, concurrency=10, poll_interval=0.05, get_hot=lambda: config.hot
    )
    for _ in range(3):
        await repo.create_task(TaskType.ORGANIZE, {})
    worker.start()
    await _until(lambda: org.now == 1)
    await asyncio.sleep(0.3)
    assert org.now == 1
    org.release.set()
    await recv(worker, 3)
    assert org.peak == 1, org.peak

    config.update({"worker": {"type_concurrency": {}}})
    org.release.clear()
    for _ in range(4):
        await repo.create_task(TaskType.ORGANIZE, {})
    await _until(lambda: org.now == 4)
    org.release.set()
    await recv(worker, 4)
    await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_exempt_claim_miss_does_not_delay_restricted_beyond_interval(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只有受限类型在排队时, 间隔一满就领下一个, 不额外多等一个 poll_interval."""
    claims = record_claims(repo, monkeypatch)
    log: list[tuple[str, float, float]] = []
    config = _config(tmp_path, {"start_interval_exempt_types": ["organize"]})
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: _Timed(log, "scrape"), TaskType.ORGANIZE: _Timed(log, "organize")},
        poll_interval=5.0,
        start_interval=INTERVAL,
        get_hot=lambda: config.hot,
    )
    for _ in range(3):
        await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    await recv(worker, 3)
    await stop_worker(worker)
    scrape = _claimed_at(claims, TaskType.SCRAPE)
    assert len(scrape) == 3
    # 回归时每个间隔要多等一个 poll_interval (5 秒)
    assert all(INTERVAL * 0.9 <= b - a < INTERVAL + 2.0 for a, b in pairwise(scrape)), scrape


@pytest.mark.asyncio(loop_scope="function")
async def test_exempt_types_added_during_interval_apply_without_waiting_it_out(
    repo: Repository, tmp_path: Path
) -> None:
    """间隔等待中途把整理加进免限列表: 下一个 poll_interval 内就领整理, 不等满整个间隔."""
    log: list[tuple[str, float, float]] = []
    config = _config(tmp_path)
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: _Timed(log, "scrape"), TaskType.ORGANIZE: _Timed(log, "organize")},
        poll_interval=0.05,
        start_interval=30.0,
        get_hot=lambda: config.hot,
    )
    await repo.create_task(TaskType.SCRAPE, {})
    await repo.create_task(TaskType.ORGANIZE, {})
    worker.start()
    await recv(worker, 1)
    config.update({"worker": {"start_interval_exempt_types": ["organize"]}})
    await recv(worker, 1, timeout=10.0)  # 回归时要等满 30 秒的间隔
    await stop_worker(worker)
    assert [n for n, _, _ in log] == ["scrape", "organize"]


@pytest.mark.asyncio(loop_scope="function")
async def test_task_done_wakes_loop_instead_of_waiting_poll_interval(repo: Repository, tmp_path: Path) -> None:
    """类型上限卡住时, 前一个结束就立刻领下一个, 不空等 poll_interval."""
    config = _config(tmp_path, {"type_concurrency": {"organize": 1}})
    log: list[tuple[str, float, float]] = []
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ORGANIZE: _Timed(log, "organize")},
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
    # 回归时第二、三个各要多等一个 poll_interval (共约 10 秒)
    assert elapsed < 4.0, elapsed


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_names_sync_runs_alone_and_excludes_facet_dedup(repo: Repository, tmp_path: Path) -> None:
    """片商 / 厂牌名同步默认并发 1, 且与分类查重不同时跑 (两者都改名 / 并入分类实体与规则)."""
    config = _config(tmp_path)
    sync, dedup = _Gate(), _Gate()
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.FACET_NAMES_SYNC: sync, TaskType.FACET_DEDUP: dedup},
        concurrency=10,
        poll_interval=0.05,
        get_hot=lambda: config.hot,
    )
    for _ in range(2):
        await repo.create_task(TaskType.FACET_NAMES_SYNC, {})
    await repo.create_task(TaskType.FACET_DEDUP, {})
    worker.start()
    await _until(lambda: sync.now == 1)
    await asyncio.sleep(0.3)  # 反向检查: 第二个同步、查重都不该被领
    assert (sync.now, dedup.now) == (1, 0)
    sync.release.set()
    await _until(lambda: dedup.now == 1)  # 同步放开后第二个同步被领、立即结束 (它的闸门已开); 同步都不在跑时查重才能领
    assert sync.peak == 1
    dedup.release.set()
    await recv(worker, 3)
    await stop_worker(worker)
    assert sync.peak == 1 and dedup.peak == 1
