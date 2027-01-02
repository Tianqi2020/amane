"""(fork) 主模型 / 英译模型轮换: 日文先译, 英文等日文译完再统一译, 不来回切换."""

from __future__ import annotations

import asyncio

import pytest

from amane.llm.model_switch import ModelSwitch
from tests.helpers import LOAD_TOLERANT_TIMEOUT

U = 0.05
"""时间单位 (秒): 各步相隔至少两个单位, 免得机器慢时先后颠倒."""
IDLE = 5 * U


async def _job(switch: ModelSwitch, name: str, primary: bool, hold: float, log: list[str]) -> None:
    async with switch.use(primary):
        log.append(f"+{name}")
        await asyncio.sleep(hold)
        log.append(f"-{name}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("desc", "jobs", "expected"),
    [
        (
            "没有日文在译: 英文直接译",
            [("E1", False, 0, 1)],
            ["+E1", "-E1"],
        ),
        (
            "日文在译时来的英文排到后面, 之后来的日文先译",
            [("J1", True, 0, 3), ("E1", False, 1, 1), ("J2", True, 2, 3)],
            ["+J1", "+J2", "-J1", "-J2", "+E1", "-E1"],
        ),
        (
            "日文之间的短空档不算译完: 英文等日文空满一段时间",
            [("J1", True, 0, 2), ("E1", False, 1, 1), ("J2", True, 4, 2)],
            ["+J1", "-J1", "+J2", "-J2", "+E1", "-E1"],
        ),
        (
            "英文在译时来的日文等英文 (含排着的) 全做完再切回",
            [("E1", False, 0, 3), ("E2", False, 1, 3), ("J1", True, 2, 1)],
            ["+E1", "+E2", "-E1", "-E2", "+J1", "-J1"],
        ),
    ],
)
async def test_switch_order(desc: str, jobs: list[tuple[str, bool, float, float]], expected: list[str]) -> None:
    switch = ModelSwitch(idle_seconds=IDLE)
    log: list[str] = []

    async def delayed(name: str, primary: bool, start: float, hold: float) -> None:
        await asyncio.sleep(start * U)
        await _job(switch, name, primary, hold * U, log)

    await asyncio.wait_for(asyncio.gather(*(delayed(*job) for job in jobs)), timeout=10)
    assert log == expected, desc


@pytest.mark.asyncio
async def test_waiting_english_does_not_block_japanese_or_leak_counts() -> None:
    """等着的英文请求被取消 (任务取消) 不留下排队计数, 之后的日文照常进."""
    switch = ModelSwitch(idle_seconds=10)
    log: list[str] = []
    japanese = asyncio.create_task(_job(switch, "J1", True, 0.05, log))
    await asyncio.sleep(0.01)
    english = asyncio.create_task(_job(switch, "E1", False, 0.0, log))
    await asyncio.sleep(0.01)
    english.cancel()
    with pytest.raises(asyncio.CancelledError):
        await english
    await japanese
    await asyncio.wait_for(_job(switch, "J2", True, 0.0, log), timeout=LOAD_TOLERANT_TIMEOUT)
    assert log == ["+J1", "-J1", "+J2", "-J2"]
    assert switch.active is True


@pytest.mark.asyncio
async def test_japanese_is_not_starved_by_english_arriving_after_it() -> None:
    """英译前后交叠地不断来: 日文请求只等比它先来的, 后来的英译排到它后面."""
    switch = ModelSwitch(idle_seconds=U)
    log: list[str] = []

    async def delayed(name: str, primary: bool, delay: float) -> None:
        await asyncio.sleep(delay * U)
        await _job(switch, name, primary, 2 * U, log)

    english = [delayed(f"E{i}", False, i) for i in range(20)]
    await asyncio.wait_for(asyncio.gather(*english, delayed("J", True, 1.5)), timeout=LOAD_TOLERANT_TIMEOUT)
    order = [entry[1:] for entry in log if entry.startswith("+")]
    assert order.index("J") <= 5
    assert len(order) == 21


@pytest.mark.asyncio
async def test_cancelled_japanese_releases_the_english_behind_it() -> None:
    switch = ModelSwitch(idle_seconds=0)
    log: list[str] = []
    first = asyncio.create_task(_job(switch, "E1", False, 5 * U, log))
    await asyncio.sleep(U)
    japanese = asyncio.create_task(_job(switch, "J1", True, 0, log))
    await asyncio.sleep(U)
    second = asyncio.create_task(_job(switch, "E2", False, 0, log))
    await asyncio.sleep(U)
    japanese.cancel()
    with pytest.raises(asyncio.CancelledError):
        await japanese
    await asyncio.wait_for(second, timeout=LOAD_TOLERANT_TIMEOUT)
    assert "+E2" in log and "-E1" not in log  # E1 还在跑时 E2 就做完了
    await first
