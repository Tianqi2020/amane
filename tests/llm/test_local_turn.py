"""(fork) 本机模型请求与转码轮流用显卡: 请求优先, 转码占着时请求最多等到上限."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx2 import ConnectError

from amane.llm import local_turn
from amane.llm.local_turn import LocalModelTurn, local_model_turn
from amane.llm.transport import llm_http_client

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture
def clock() -> list[float]:
    return [100.0]


@pytest.fixture
def turn(monkeypatch: pytest.MonkeyPatch, clock: list[float]) -> LocalModelTurn:
    fresh = LocalModelTurn(clock=lambda: clock[0], wait_s=5)
    monkeypatch.setattr(local_turn, "_TURN", fresh)
    return fresh


async def _use(turn: LocalModelTurn, entered: asyncio.Event, leave: asyncio.Event) -> None:
    async with turn.using():
        entered.set()
        await leave.wait()


async def test_wanted_while_in_flight_and_for_a_while_after(turn: LocalModelTurn, clock: list[float]) -> None:
    assert not turn.wanted(180)
    async with turn.using():
        clock[0] += 1000
        assert turn.wanted(180) and not turn.take()
    assert turn.wanted(180)
    clock[0] += 180
    assert not turn.wanted(180)
    assert turn.take() and turn.take() and turn.taken
    turn.give_back()
    turn.give_back()
    assert not turn.taken


async def test_a_request_waits_until_given_back(turn: LocalModelTurn) -> None:
    assert turn.take()
    entered, leave = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(_use(turn, entered, leave))
    await asyncio.sleep(0.05)
    assert not entered.is_set() and turn.users == 1 and turn.wanted(0), "在等的也算有人要用"
    turn.give_back()
    await asyncio.wait_for(entered.wait(), 1)
    leave.set()
    await task


async def test_a_request_goes_anyway_at_the_limit(clock: list[float]) -> None:
    turn = LocalModelTurn(clock=lambda: clock[0], wait_s=0.05)
    assert turn.take()
    async with asyncio.timeout(1), turn.using():
        assert turn.taken and turn.users == 1
    assert turn.users == 0


@pytest.mark.parametrize("waiting", [True, False], ids=["还在等", "已发出"])
@pytest.mark.parametrize("ending", ["cancel", "error"])
async def test_nothing_stays_counted(turn: LocalModelTurn, ending: str, waiting: bool) -> None:
    if waiting:
        assert turn.take()

    async def use() -> None:
        async with turn.using():
            if ending == "error":
                raise RuntimeError("boom")
            await asyncio.Event().wait()

    task = asyncio.create_task(use())
    await asyncio.sleep(0.02)
    if waiting and ending == "error":
        turn.give_back()
    else:
        task.cancel()
    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        await task
    assert turn.users == 0


@pytest_asyncio.fixture(loop_scope="function")
async def port() -> AsyncGenerator[tuple[int, list[int]]]:
    """固定答复 200 的服务, 同时记下收到每个请求时在途的请求数."""
    seen: list[int] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        seen.append(local_model_turn().users)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    listener = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield listener.sockets[0].getsockname()[1], seen
    listener.close()
    await listener.wait_closed()


async def test_requests_to_this_machine_are_counted(turn: LocalModelTurn, port: tuple[int, list[int]]) -> None:
    number, seen = port
    url = f"http://127.0.0.1:{number}/v1"
    async with llm_http_client(url, proxy=None, timeout=5) as client:
        assert (await client.get(url)).status_code == 200
    assert seen == [1] and turn.users == 0 and turn.wanted(180)


async def test_other_services_are_not_counted(turn: LocalModelTurn, port: tuple[int, list[int]]) -> None:
    """非本机地址的客户端经代理发出 (这里的服务充当代理), 不占显卡, 也不等."""
    number, seen = port
    assert turn.take()
    async with (
        asyncio.timeout(1),
        llm_http_client("http://model.example/v1", proxy=f"http://127.0.0.1:{number}", timeout=5) as client,
    ):
        assert (await client.get("http://model.example/v1")).status_code == 200
    assert seen == [0] and not turn.wanted(180)


async def test_a_failed_request_is_given_up(turn: LocalModelTurn) -> None:
    async with llm_http_client("http://127.0.0.1:1/v1", proxy=None, timeout=5) as client:
        with pytest.raises(ConnectError):
            await client.get("http://127.0.0.1:1/v1")
    assert turn.users == 0
