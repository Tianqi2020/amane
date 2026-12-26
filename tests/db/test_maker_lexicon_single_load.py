"""(fork) 片商词表缓存过期时, 并发调用只整表读一次."""

import asyncio
from collections.abc import Iterable

import pytest

from amane.aggregate.maker_composite import MakerLexicon
from amane.db import maker_lexicon
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_concurrent_calls_load_once_retry_after_error_and_reload_when_expired(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds = 0
    fail = True
    build = MakerLexicon.build

    def counting(names: Iterable[str | None], pairs: Iterable[tuple[str, str | None]]) -> MakerLexicon:
        nonlocal builds
        builds += 1
        if fail:
            raise RuntimeError("boom")
        return build(names, pairs)

    monkeypatch.setattr(maker_lexicon.MakerLexicon, "build", counting)
    with pytest.raises(RuntimeError, match="boom"):
        await repo.maker_lexicon()
    fail = False
    async with asyncio.timeout(10):  # 抛错后锁已放开
        results = await asyncio.gather(*(repo.maker_lexicon() for _ in range(5)))
    assert builds == 2
    assert all(r is results[0] for r in results)

    monkeypatch.setattr(maker_lexicon, "_TTL", -1.0)  # 过期
    assert await repo.maker_lexicon() is not results[0]
    assert builds == 3
