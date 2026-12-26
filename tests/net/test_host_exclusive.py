"""同主机独占段 (``net/host_exclusive.py``)."""

from __future__ import annotations

import asyncio
import contextvars

import pytest

from amane.net.host_exclusive import HostExclusive
from tests.helpers import LOAD_TOLERANT_TIMEOUT

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_own_requests_pass_inside_the_segment_and_others_wait() -> None:
    ex = HostExclusive()
    log: list[str] = []

    async def other() -> None:
        async with ex.shared("h"):
            log.append("other")

    async with ex.exclusive("h"):
        task = asyncio.create_task(other(), context=contextvars.Context())  # 别的任务: 不继承本段的上下文
        await asyncio.sleep(0.01)
        async with ex.shared("h"):  # 本段自己的请求
            log.append("own")
        assert log == ["own"]
    await task
    assert log == ["own", "other"]


async def test_other_hosts_are_not_blocked() -> None:
    ex = HostExclusive()
    async with ex.exclusive("a"), asyncio.timeout(LOAD_TOLERANT_TIMEOUT), ex.shared("b"):
        pass


async def test_nested_shared_does_not_deadlock_with_a_waiting_exclusive() -> None:
    ex = HostExclusive()
    entered = asyncio.Event()
    go = asyncio.Event()

    async def outer() -> None:
        async with ex.shared("h"):
            entered.set()
            await go.wait()
            async with ex.shared("h"):  # 请求套请求: 独占者在排队时也不能把它挡住
                pass

    task = asyncio.create_task(outer())
    await entered.wait()
    waiting = asyncio.create_task(_take(ex))
    await asyncio.sleep(0.01)
    go.set()
    async with asyncio.timeout(2):
        await asyncio.gather(task, waiting)


async def _take(ex: HostExclusive) -> None:
    async with ex.exclusive("h"):
        pass


async def test_exclusive_segments_run_one_at_a_time() -> None:
    ex = HostExclusive()
    order: list[str] = []

    async def segment(tag: str) -> None:
        async with ex.exclusive("h"):
            order.append(f"{tag}-in")
            await asyncio.sleep(0.01)
            order.append(f"{tag}-out")

    await asyncio.gather(segment("a"), segment("b"))
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"])
