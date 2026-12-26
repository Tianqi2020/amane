"""(fork) 补问状态的盘点缓存: clear 之后旧的重算不写回; 同时来的请求只算一次."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.handlers import online_check

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class Fake:
    """代替全库盘点: 第 n 次的结果是 n, 放行了才返回."""

    def __init__(self) -> None:
        self.gates: list[asyncio.Event] = []

    async def __call__(self, *args: object) -> int:
        self.gates.append(gate := asyncio.Event())
        number = len(self.gates)
        await gate.wait()
        return number


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_concurrent_requests_compute_once(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(online_check, "_inventory", fake := Fake())
    cache = online_check.InventoryCache()
    waiting = [asyncio.create_task(cache.get(repo, HotSettings(), None, 200)) for _ in range(5)]
    await _settle()
    assert len(fake.gates) == 1
    waiting[0].cancel()  # 走掉一个请求, 别人还等得到
    await _settle()
    fake.gates[0].set()
    assert await asyncio.gather(*waiting[1:]) == [1, 1, 1, 1]


async def test_refresh_started_before_clear_is_thrown_away(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(online_check, "_inventory", fake := Fake())
    cache, hot = online_check.InventoryCache(), HotSettings()
    first = asyncio.create_task(cache.get(repo, hot, None, 200))
    await _settle()
    fake.gates[0].set()
    assert await first == 1
    monkeypatch.setattr(online_check, "INVENTORY_TTL", 0.0)
    assert await cache.get(repo, hot, None, 200) == 1  # 起了后台重算
    await _settle()
    monkeypatch.setattr(online_check, "INVENTORY_TTL", 3600.0)
    cache.clear()
    after = asyncio.create_task(cache.get(repo, hot, None, 200))
    await _settle()
    assert len(fake.gates) == 3  # 不并到 clear 之前那次上
    fake.gates[2].set()
    assert await after == 3
    fake.gates[1].set()  # 旧的后算完
    await _settle()
    assert await cache.get(repo, hot, None, 200) == 3
