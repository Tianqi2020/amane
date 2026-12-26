"""(fork) 演员名册缓存过期时, 并发调用只整表读一次."""

import asyncio

import pytest

from amane.db.repository import Repository
from amane.handlers.cast_roster import CastRosterCache

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_concurrent_calls_load_once_retry_after_error_and_reload_when_expired(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    fail = True

    async def load() -> dict[str, frozenset[int]]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        if fail:
            raise RuntimeError("boom")
        return {"a": frozenset({calls})}

    monkeypatch.setattr(repo, "actor_match_entities", load)
    cache = CastRosterCache(repo, ttl=60.0)
    with pytest.raises(RuntimeError, match="boom"):
        await cache.keys()
    fail = False
    async with asyncio.timeout(5):  # 抛错后锁已放开
        results = await asyncio.gather(*(cache.keys() for _ in range(5)))
    assert calls == 2
    assert results == [{"a": frozenset({2})}] * 5

    cache._ttl = -1.0  # 过期
    assert await cache.keys() == {"a": frozenset({3})}
