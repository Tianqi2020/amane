"""主机门排队优先级: 演员刮削的请求先于影片刮削, 同级先来后到, 等太久的影片请求不饿死, 限速语义不变."""

from __future__ import annotations

import asyncio
import itertools
import time
from unittest.mock import AsyncMock

import pytest

from amane.concurrency import priority as prio
from amane.crawlers import host_gate
from amane.crawlers.http import HttpClient
from amane.crawlers.priority_lock import PrioritySemaphore, actor_request
from tests.helpers import LOAD_TOLERANT_TIMEOUT


def _client(actor_first: bool = True) -> HttpClient:
    web = AsyncMock()
    web.host_gate_actor_first = actor_first
    return HttpClient(web=web)


async def _run_queue(
    client: HttpClient, kinds: list[str], *, host: str = "prio.example", gap: float = 0.0, interval: float = 0.0
) -> list[str]:
    """先让一个请求占着门, 再按 ``kinds`` 顺序排入 (``actor`` / ``film``), 返回实际执行顺序."""
    order: list[str] = []
    release = asyncio.Event()

    async def holder() -> None:
        await release.wait()

    async def make(kind: str, index: int) -> None:
        token = actor_request.set(kind == "actor")
        try:

            async def call() -> None:
                order.append(f"{kind}{index}")

            await host_gate.paced(client, host, interval, call)
        finally:
            actor_request.reset(token)

    first = asyncio.create_task(host_gate.paced(client, host, interval, holder))
    await asyncio.sleep(0.01)
    tasks = []
    for index, kind in enumerate(kinds):
        tasks.append(asyncio.create_task(make(kind, index)))
        await asyncio.sleep(gap or 0.005)
    release.set()
    await asyncio.gather(first, *tasks)
    return order


@pytest.mark.asyncio
async def test_actor_requests_go_before_film_requests_fifo_within_class() -> None:
    order = await _run_queue(_client(), ["film", "film", "actor", "film", "actor"])
    assert order == ["actor2", "actor4", "film0", "film1", "film3"]


@pytest.mark.asyncio
async def test_disabled_is_plain_fifo() -> None:
    order = await _run_queue(_client(actor_first=False), ["film", "film", "actor", "film", "actor"])
    assert order == ["film0", "film1", "actor2", "film3", "actor4"]


@pytest.mark.asyncio
async def test_setting_toggle_applies_to_existing_gate() -> None:
    client = _client(actor_first=False)
    assert host_gate.gate_for(client, "t.example").actor_first is False
    client.web_client.host_gate_actor_first = True
    assert host_gate.gate_for(client, "t.example").actor_first is True


@pytest.mark.asyncio
async def test_slot_paced_host_also_prioritizes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "SLOT_PACED_HOSTS", {"slot.example": 0.0})
    monkeypatch.setattr(host_gate, "SLOT_MAX_IN_FLIGHT", 1)
    order = await _run_queue(_client(), ["film", "actor", "film", "actor"], host="slot.example")
    assert order == ["actor1", "actor3", "film0", "film2"]


@pytest.mark.asyncio
async def test_aged_film_request_is_not_starved(monkeypatch: pytest.MonkeyPatch) -> None:
    """影片请求等满 AGING_SECONDS 后与演员同级, 且因为到得早排在后到的演员前面."""
    monkeypatch.setattr(prio, "AGING_SECONDS", 0.05)
    order = await _run_queue(_client(), ["film", "actor", "actor"], gap=0.04)
    assert order == ["film0", "actor1", "actor2"]


@pytest.mark.asyncio
async def test_fresh_film_request_still_waits_for_actors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prio, "AGING_SECONDS", 60.0)
    order = await _run_queue(_client(), ["film", "actor", "actor"], gap=0.04)
    assert order == ["actor1", "actor2", "film0"]


@pytest.mark.asyncio
async def test_interval_unchanged_by_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    client = _client()
    starts: list[float] = []

    async def call() -> None:
        starts.append(time.monotonic())

    async def one(is_actor: bool) -> None:
        token = actor_request.set(is_actor)
        try:
            await host_gate.paced(client, "iv.example", 0.05, call)
        finally:
            actor_request.reset(token)

    await asyncio.gather(*(one(i % 2 == 0) for i in range(5)))
    assert len(starts) == 5
    assert all(b - a >= 0.045 for a, b in itertools.pairwise(starts))


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_leak_slot() -> None:
    sem = PrioritySemaphore(1)
    await sem.acquire()
    waiter = asyncio.create_task(sem.acquire(high=True))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    sem.release()
    await asyncio.wait_for(sem.acquire(), LOAD_TOLERANT_TIMEOUT)  # 名额没丢


@pytest.mark.asyncio
async def test_granted_then_cancelled_gives_slot_back() -> None:
    sem = PrioritySemaphore(1)
    await sem.acquire()
    waiter = asyncio.create_task(sem.acquire())
    await asyncio.sleep(0.01)
    sem.release()  # 名额分给 waiter, 但它还没来得及运行
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.wait_for(sem.acquire(), LOAD_TOLERANT_TIMEOUT)


@pytest.mark.asyncio
async def test_fetch_as_actor_marks_overridden_fetch() -> None:
    """子类重写了 ``fetch`` (如 sougouwiki / avwiki_perfect) 时, 经 ``fetch_as_actor`` 调用仍标为演员请求."""
    from amane.crawlers.priority_lock import actor_request, fetch_as_actor

    seen: list[bool] = []

    class Overridden:
        async def fetch(self, name: str, /) -> str:
            seen.append(actor_request.get())
            return name

    assert await fetch_as_actor(Overridden(), "x") == "x"
    assert seen == [True]
    assert actor_request.get() is False


def test_actor_lookup_call_sites_use_fetch_as_actor() -> None:
    """演员刮削与艺名核对查找名的调用处都经 ``fetch_as_actor`` (防止绕开优先标记)."""
    import inspect

    from amane.handlers import actor_scrape, facet_dedup

    for mod in (actor_scrape, facet_dedup):
        src = inspect.getsource(mod)
        assert "await crawler.fetch(name)" not in src
        assert "fetch_as_actor(crawler, name)" in src
