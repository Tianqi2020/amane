"""(fork) 限速门前按任务优先级放行: 用户手动点的任务 (优先级高) 不排在一长串批量刮削后面; 同级先来后到; 限速本身不变."""

from __future__ import annotations

import asyncio
import random

import pytest

from amane.concurrency.priority import PrioritySemaphore, bind_task_priority, task_priority
from amane.net.http import RateLimiters, SpacedLimiter
from tests.helpers import LOAD_TOLERANT_TIMEOUT


async def _order(gate_acquire, gate_release, waiters: list[tuple[str, int, bool]]) -> list[str]:
    """先占住门, 再按顺序排入 ``waiters`` (名字, 任务优先级, high), 放开后返回实际放行顺序."""
    order: list[str] = []
    await gate_acquire()

    async def one(name: str, prio: int, high: bool) -> None:
        with bind_task_priority(prio):
            await gate_acquire(high)
        order.append(name)
        gate_release()

    tasks = []
    for name, prio, high in waiters:
        tasks.append(asyncio.create_task(one(name, prio, high)))
        await asyncio.sleep(0)  # 保证到达顺序
    gate_release()
    await asyncio.gather(*tasks)
    return order


@pytest.mark.parametrize(
    ("waiters", "expected"),
    [
        pytest.param([("a", 0, False), ("b", 0, False), ("c", 0, False)], ["a", "b", "c"], id="same_priority_is_fifo"),
        pytest.param(
            [("batch1", 0, False), ("manual", 10, False), ("retry", -2, False), ("batch2", 0, False)],
            ["manual", "batch1", "batch2", "retry"],
            id="task_priority_first",
        ),
        pytest.param(
            [("film", 0, False), ("actor", 0, True), ("manual_film", 10, False)],
            ["manual_film", "actor", "film"],
            id="task_priority_beats_actor_first",
        ),
    ],
)
@pytest.mark.asyncio
async def test_priority_semaphore_order(waiters: list[tuple[str, int, bool]], expected: list[str]) -> None:
    sem = PrioritySemaphore(1)

    async def acquire(high: bool = False) -> None:
        await sem.acquire(high=high)

    assert await _order(acquire, sem.release, waiters) == expected
    assert not sem.locked() and sem.waiting == 0


@pytest.mark.asyncio
async def test_explicit_priority_overrides_context_and_cancel_hands_slot_on() -> None:
    sem = PrioritySemaphore(1)
    await sem.acquire()
    with bind_task_priority(10):
        low = asyncio.create_task(sem.acquire(priority=-1))
    await asyncio.sleep(0)
    high = asyncio.create_task(sem.acquire(priority=5))
    await asyncio.sleep(0)
    high.cancel()  # 排队中被取消: 不占名额
    await asyncio.gather(high, return_exceptions=True)
    sem.release()
    await asyncio.wait_for(low, LOAD_TOLERANT_TIMEOUT)
    assert task_priority.get() == 0
    sem.release()
    assert not sem.locked()


@pytest.mark.asyncio
async def test_rate_limiter_slot_releases_by_task_priority() -> None:
    """站点并发名额 (javdb 的 max_concurrency=1) 前排队: 优先级高的任务先拿到."""
    limiters = RateLimiters(default_rate=1000)
    limiters.set_max_concurrency("javdb.example.test", 1)
    held = limiters.slot("javdb.example.test")
    order: list[str] = []

    async def one(name: str, prio: int) -> None:
        with bind_task_priority(prio):
            async with limiters.slot("javdb.example.test"):
                order.append(name)

    await held.__aenter__()
    tasks = []
    for name, prio in [("batch", 0), ("manual", 10), ("batch2", 0)]:
        tasks.append(asyncio.create_task(one(name, prio)))
        await asyncio.sleep(0)
    await held.__aexit__(None, None, None)
    await asyncio.gather(*tasks)
    assert order == ["manual", "batch", "batch2"]


@pytest.mark.asyncio
async def test_spaced_limiter_keeps_interval_and_honours_priority() -> None:
    """带抖动的限速器 (javdb / javlibrary): 间隔一个不少, 排队中的按任务优先级放行."""
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(round(seconds, 3))
        now[0] += seconds
        await asyncio.sleep(0)  # 让出事件循环, 别的等待者才能排进来

    limiter = SpacedLimiter(0.1, 0.0, rng=random.Random(0), clock=lambda: now[0], sleep=fake_sleep)
    order: list[str] = []

    async def one(name: str, prio: int) -> None:
        with bind_task_priority(prio):
            await limiter.acquire()
        order.append(name)

    await limiter.acquire()  # 第一个立即放行, 之后每个都要等 10 秒
    await asyncio.gather(*(one(name, prio) for name, prio in [("first", 0), ("batch", 0), ("manual", 10)]))
    assert slept == [10.0, 10.0, 10.0]
    assert order == ["first", "manual", "batch"]
