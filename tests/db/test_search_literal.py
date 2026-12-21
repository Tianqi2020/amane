"""(fork) 各列表的搜索框: 用户输入的 ``%`` ``_`` ``\\`` 按字面匹配, 不当通配符."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind
from amane.db.repo_types import ActorBrowseParams

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from amane.db.repository import Repository

#: 每种列表里各有这两个名字; 不转义时, 搜第二列的词会把另一个也带出来.
PLAIN, SPECIAL = "甲AxB乙", "甲A_B乙"
CASES = [("A_B", {SPECIAL}), ("A%B", set()), ("_", {SPECIAL}), ("%", set()), ("\\", set()), ("甲", {PLAIN, SPECIAL})]


async def _seed(repo: Repository) -> int:
    feed = await repo.create_feed(name="feed", url="https://example.com/feed.xml")
    assert feed.id is not None
    for index, name in enumerate((PLAIN, SPECIAL)):
        await repo.upsert_metadata(
            number=f"LIT-00{index}", title=name, actors=[name], studio=name, series=name, tags=[name]
        )
        await repo.create_feed_item(feed.id, f"key-{index}", title=name)
    return feed.id


@pytest.mark.asyncio(loop_scope="function")
async def test_wildcards_match_literally(repo: Repository) -> None:
    feed_id = await _seed(repo)

    async def facet_names(kind: FacetKind, text: str) -> set[str]:
        return {item.name for item in (await repo.list_facets(kind, search=text, limit=50))[0]}

    async def metadata(text: str) -> set[str]:
        return {row.title or "" for row in (await repo.list_metadata(keyword=text, limit=50))[0]}

    async def actors(text: str) -> set[str]:
        return {row.name for row in (await repo.browse_actors(ActorBrowseParams(search=text, limit=50)))[0]}

    async def shelf(text: str) -> set[str]:
        return {row.name for row in (await repo.series_shelf(search=text))[0]}

    async def feed_items(text: str) -> set[str]:
        return {item.title or "" for item, _ in (await repo.list_feed_items(feed_id, search=text))[0]}

    lists: dict[str, Callable[[str], Awaitable[set[str]]]] = {
        "片库": metadata,
        "演员": actors,
        "系列页签": shelf,
        "订阅条目": feed_items,
        "分类 (关联类)": lambda text: facet_names(FacetKind.TAG, text),
        "分类 (标量类)": lambda text: facet_names(FacetKind.STUDIO, text),
        "分类 (演员)": lambda text: facet_names(FacetKind.ACTOR, text),
    }
    for name, search in lists.items():
        for text, expected in CASES:
            assert await search(text) == expected, f"{name} 搜 {text!r}"
