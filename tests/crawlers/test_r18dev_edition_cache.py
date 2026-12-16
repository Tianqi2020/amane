"""(fork) 一次刮削内共用 r18 镜像商品查询 (Q179): 作用域内同键只查一次, 作用域外不缓存, 失败不缓存."""

import asyncio

import pytest

from amane.crawlers.r18dev.edition_cache import cached_edition_rows, edition_rows_scope


class _Loader:
    def __init__(self, *, fail_first: bool = False) -> None:
        self.calls = 0
        self.fail_first = fail_first

    async def __call__(self) -> list[dict]:
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail_first and self.calls == 1:
            raise OSError("db down")
        return [{"content_id": "club00613"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keys", "expected_calls"),
    [
        ([("CLUB-613", "club00613"), ("CLUB-613", "club00613")], 1),  # DMM 与 r18dev 同锚: 共用
        ([("CLUB-613", "club00613"), ("CLUB-613", "h_1234club00613")], 2),  # 锚点不同: 不共用
        ([("CLUB-613", None), ("CLUB-614", None)], 2),  # 番号不同
    ],
)
async def test_shared_within_scope(keys: list[tuple[str, str | None]], expected_calls: int) -> None:
    loader = _Loader()
    with edition_rows_scope():
        for number, anchor in keys:
            await cached_edition_rows(number, anchor, loader)
    assert loader.calls == expected_calls


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_query() -> None:
    loader = _Loader()
    with edition_rows_scope():
        results = await asyncio.gather(*(cached_edition_rows("CLUB-613", "club00613", loader) for _ in range(3)))
    assert loader.calls == 1
    assert all(r == [{"content_id": "club00613"}] for r in results)


@pytest.mark.asyncio
async def test_no_scope_no_cache_and_scopes_are_independent() -> None:
    loader = _Loader()
    await cached_edition_rows("CLUB-613", None, loader)
    await cached_edition_rows("CLUB-613", None, loader)
    assert loader.calls == 2
    with edition_rows_scope():
        await cached_edition_rows("CLUB-613", None, loader)
    with edition_rows_scope():
        await cached_edition_rows("CLUB-613", None, loader)
    assert loader.calls == 4  # 下一次刮削重新查


@pytest.mark.asyncio
async def test_failure_not_cached_and_rows_are_copies() -> None:
    loader = _Loader(fail_first=True)
    with edition_rows_scope():
        with pytest.raises(OSError, match="db down"):
            await cached_edition_rows("CLUB-613", None, loader)
        first = await cached_edition_rows("CLUB-613", None, loader)
        first[0]["content_id"] = "mutated"
        again = await cached_edition_rows("CLUB-613", None, loader)
    assert loader.calls == 2
    assert again == [{"content_id": "club00613"}]
