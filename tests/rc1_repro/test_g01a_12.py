"""G01a-12: 按一个编号反查演员不应遍历整个内存索引.

前提: 索引随演员库线性增长 (这里直接填 30000 个键, 约等于几千位演员、每位约 10 个页面编号), 查一位的编号. 只测扫描量与耗时, 不碰库."""

from __future__ import annotations

import time
from typing import Any, cast

import pytest

from amane.db.actor_page_index import ActorPageIndex


class _Counting(dict):  # type: ignore[type-arg]
    visited = 0

    def items(self) -> Any:
        for item in super().items():
            self.visited += 1
            yield item


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["owners_anywhere", "contested"])
async def test_reverse_lookup_does_not_walk_the_whole_index(call: str) -> None:
    index = ActorPageIndex()
    owners = _Counting({(f"site{i % 8}", "fanza", str(i)): {i} for i in range(30_000)})
    index._owners = owners
    index._built = True
    session = cast("Any", None)  # 已建好且没有待更新的演员: 不读库
    began = time.perf_counter()
    if call == "owners_anywhere":
        assert await index.owners_anywhere(session, "fanza", "7") == {7}
    else:
        assert await index.contested(session) == set()
    elapsed = (time.perf_counter() - began) * 1000
    assert owners.visited <= 100, f"{call} visited {owners.visited} entries, {elapsed:.1f} ms"
