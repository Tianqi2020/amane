"""同一时间只算一份的读取."""

from __future__ import annotations

import asyncio

import pytest

from amane.concurrency.single_run import SingleRun

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Reads:
    """每次读取先记下开始时的数据, 等放行才返回."""

    def __init__(self) -> None:
        self.data = 0
        self.started = 0
        self.active = 0
        self.most = 0
        self.gate = asyncio.Event()
        self.errors: list[Exception] = []

    async def read(self) -> int:
        self.started += 1
        self.active += 1
        self.most = max(self.most, self.active)
        seen = self.data
        try:
            await self.gate.wait()
            if self.errors:
                raise self.errors.pop(0)
            return seen
        finally:
            self.active -= 1


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_requests_pile_into_one_running_and_one_waiting() -> None:
    reads, shared = _Reads(), SingleRun[int]("t")
    first = [asyncio.create_task(shared.run(reads.read)) for _ in range(3)]
    await _settle()
    reads.data = 1  # 第一份已经读过数据, 之后才改的: 后到的请求必须看到新值
    later = [asyncio.create_task(shared.run(reads.read)) for _ in range(20)]
    await _settle()
    assert reads.started == 1
    reads.gate.set()
    assert await asyncio.gather(*first) == [0, 0, 0]
    assert await asyncio.gather(*later) == [1] * 20
    assert (reads.started, reads.most) == (2, 1)

    reads.data = 2
    assert await shared.run(reads.read) == 2  # 没有积压时照常马上算


async def test_error_reaches_its_waiters_and_the_next_one_still_runs() -> None:
    reads, shared = _Reads(), SingleRun[int]("t")
    reads.errors = [ValueError("boom")]
    first = [asyncio.create_task(shared.run(reads.read)) for _ in range(2)]
    await _settle()
    later = asyncio.create_task(shared.run(reads.read))
    await _settle()
    reads.gate.set()
    assert [type(e) for e in await asyncio.gather(*first, return_exceptions=True)] == [ValueError, ValueError]
    assert await later == 0


async def test_one_request_leaving_does_not_stop_the_others() -> None:
    reads, shared = _Reads(), SingleRun[int]("t")
    leaving, staying = (asyncio.create_task(shared.run(reads.read)) for _ in range(2))
    await _settle()
    leaving.cancel()
    await _settle()
    assert leaving.cancelled()
    reads.gate.set()
    assert await staying == 0
    assert reads.started == 1
