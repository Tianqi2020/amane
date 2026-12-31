"""(fork, Q455) 演员页面索引的反查不遍历整个索引, 增删演员后结果仍与整表一致."""

from __future__ import annotations

from typing import Any, cast

import pytest

from amane.db.actor_page_index import MERGED, TITLES, ActorPageIndex


class _Counting(dict):  # type: ignore[type-arg]
    visited = 0

    def items(self) -> Any:
        for item in super().items():
            self.visited += 1
            yield item


@pytest.mark.asyncio
async def test_reverse_lookups_follow_adds_and_drops_without_walking_the_index() -> None:
    index = ActorPageIndex()
    for i in range(3000):
        index._add(i, {("minnano", "fanza", str(i))})
    index._add(5000, {("avbase", "fanza", "7"), (TITLES, "name", "x")})
    index._add(5001, {(MERGED, "fanza", "9"), (TITLES, "name", "x")})
    index._built = True
    index._owners = owners = _Counting(index._owners)
    session = cast("Any", None)  # 已建好且没有待更新的演员: 不读库

    assert await index.owners_anywhere(session, "fanza", "7") == {7, 5000}
    assert await index.owners_anywhere(session, "fanza", "9") == {9}  # 库里合并后的编号不算
    assert await index.contested(session) == {7, 5000, 9, 5001}  # 页面标题不算编号
    assert owners.visited == 0

    index._drop(5000)
    assert await index.owners_anywhere(session, "fanza", "7") == {7}
    assert await index.contested(session) == {9, 5001}
    index._drop(9)
    assert await index.owners_anywhere(session, "fanza", "9") == set()
    assert await index.contested(session) == set()
