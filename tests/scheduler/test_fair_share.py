"""worker.fair_share: 每种有排队任务的类型保底工作位, 大批量低优先级以上的类型不再把别的类型一直挡在后面."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import stop_worker

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Gate(TaskHandler):
    """记下开始顺序, 等放行才结束 (占着工作位)."""

    payload_type = dict

    def __init__(self, order: list[str], gate: asyncio.Event) -> None:
        self.order = order
        self.gate = gate

    async def handle(self, payload: dict):
        self.order.append(payload["k"])
        await self.gate.wait()
        return TaskResult(success=True, result={})


def _config(tmp_path: Path, **worker: object) -> ConfigManager:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update(
        {"worker": {"concurrency": 3, "fair_share_slots": 1, "held_types": [], **worker}}
    )  # 新装默认扣住整理 (D-01), 这里的用例要它能认领
    return config


async def _run(repo: Repository, config: ConfigManager, expect: int) -> list[str]:
    order: list[str] = []
    gate = asyncio.Event()
    handlers = {t: _Gate(order, gate) for t in (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE, TaskType.ORGANIZE)}
    worker = AsyncWorker(
        repo=repo,
        handlers=handlers,
        concurrency=config.hot.worker.concurrency,
        poll_interval=0.05,
        get_hot=lambda: config.hot,
    )
    worker.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while len(order) < expect:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)  # 多余的认领 (不该有) 有时间出现
        return list(order)
    finally:
        gate.set()
        await stop_worker(worker)


async def _queue_backlog(repo: Repository) -> None:
    for i in range(4):
        await repo.create_task(TaskType.SCRAPE, {"k": f"s{i}"}, priority=0)
    for i in range(2):
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"k": f"a{i}"}, priority=-1)


async def test_lower_priority_type_gets_a_slot_while_a_big_batch_is_queued(repo: Repository, tmp_path: Path) -> None:
    await _queue_backlog(repo)
    started = await _run(repo, _config(tmp_path), expect=3)
    assert len(started) == 3 and any(k.startswith("a") for k in started)
    assert started[0] == "s0" and started[1] == "a0"  # 先按优先级取第一个, 再给没有名额的类型保底


async def test_switch_off_is_strict_global_priority(repo: Repository, tmp_path: Path) -> None:
    await _queue_backlog(repo)
    started = await _run(repo, _config(tmp_path, fair_share=False), expect=3)
    assert started == ["s0", "s1", "s2"]


async def test_interactive_and_management_priority_still_goes_first(repo: Repository, tmp_path: Path) -> None:
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"k": "a0"}, priority=-1)
    await repo.create_task(TaskType.SCRAPE, {"k": "s0"}, priority=0)
    await repo.create_task(TaskType.ORGANIZE, {"k": "manual"}, priority=10)
    started = await _run(repo, _config(tmp_path, concurrency=1), expect=1)
    assert started == ["manual"]


async def test_order_inside_a_type_is_still_by_priority(repo: Repository, tmp_path: Path) -> None:
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"k": "a_low"}, priority=-2)
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"k": "a_high"}, priority=-1)
    await repo.create_task(TaskType.SCRAPE, {"k": "s0"}, priority=0)
    started = await _run(repo, _config(tmp_path, concurrency=2), expect=2)
    assert started == ["s0", "a_high"]


async def test_claim_filters(repo: Repository) -> None:
    await repo.create_task(TaskType.SCRAPE, {"k": "s"}, priority=0)
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"k": "a"}, priority=-1)
    assert await repo.queued_types() == {TaskType.SCRAPE, TaskType.ACTOR_SCRAPE}
    assert await repo.queued_types([TaskType.SCRAPE]) == {TaskType.ACTOR_SCRAPE}
    assert await repo.claim_next_task(min_priority=1) is None
    only = await repo.claim_next_task(only_types=[TaskType.ACTOR_SCRAPE])
    assert only is not None and only.type is TaskType.ACTOR_SCRAPE


async def test_freed_slot_goes_to_recompute_not_to_older_site_backfill(repo: Repository, tmp_path: Path) -> None:
    """大量 -4 补抓在跑 (含让位中) 时, 空出的下一个工作位给 -3 的重算, 不给更早创建的 -4 补抓."""
    order: list[str] = []
    gates: dict[str, asyncio.Event] = {}

    class _Each(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            pass

        async def handle(self, payload: dict):
            order.append(payload["k"])
            await gates.setdefault(payload["k"], asyncio.Event()).wait()
            return TaskResult(success=True, result={})

    async def started(count: int) -> None:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while len(order) < count:
                await asyncio.sleep(0.02)

    ids = [
        (await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": i, "k": f"b{i}"}, priority=-4)).id for i in range(5)
    ]
    config = _config(tmp_path, concurrency=1)
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.ACTOR_SCRAPE: _Each()},
        concurrency=1,
        poll_interval=0.05,
        max_parked=2,
        get_hot=lambda: config.hot,
    )
    worker.start()
    try:
        for n in (1, 2):
            await started(n)
            assert worker._parks.park(ids[n - 1] or 0)  # 模拟在限速门前让位
        await started(3)
        assert not worker._parks.park(ids[2] or 0)  # 让位名额满了: 第三条占着唯一的工作位
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 100, "k": "recompute", "offline": True}, priority=-3)
        gates[order[2]].set()
        await started(4)
        assert order == ["b0", "b1", "b2", "recompute"]
    finally:
        for i in range(5):
            gates.setdefault(f"b{i}", asyncio.Event()).set()
        gates.setdefault("recompute", asyncio.Event()).set()
        await stop_worker(worker)
