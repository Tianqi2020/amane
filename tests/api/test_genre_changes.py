"""(fork) 经接口改分类映射 / 标签译名: 有记录、能撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.enums import Language
from amane.parsing.genre_canon import genre_key, load_genres

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

CHEER = next(g.code for g in load_genres() if g.ja == "尻フェチ")


async def test_api_mapping_change_is_logged_and_revertible(client: AsyncClient, repo: Repository) -> None:
    key = genre_key("编出来的写法")
    ok = await client.put("genres/mappings", json={"source_name": "编出来的写法", "action": "map", "code": CHEER})
    assert ok.status_code == 204

    [entry] = (await client.get("genres/changes")).json()
    assert (entry["log"], entry["actor"], entry["change"], entry["before"]) == ("genre_mapping", "api", "added", None)

    assert (await client.post(f"genres/changes/{entry['id']}/revert")).status_code == 204
    assert key not in await repo.get_genre_mappings([key])
    newest = (await client.get("genres/changes", params={"limit": 1})).json()[0]
    assert newest["change"] == "removed"
    assert (await client.post("genres/changes/999999/revert")).status_code == 404


async def test_translation_of_a_table_genre_cannot_be_overridden(client: AsyncClient, repo: Repository) -> None:
    row = await repo.add_tag_translation("尻フェチ", "美臀", Language.ZH_CN)
    free = await repo.add_tag_translation("编出来のもの", "编出来的", Language.ZH_CN)
    assert free.id is not None

    assert (await client.patch(f"tag-translations/{row.id}", json={"translated": "臀控"})).status_code == 409
    assert (await client.patch(f"tag-translations/{free.id}", json={"translated": "另一个"})).status_code == 200
    [entry] = (await client.get("genres/changes")).json()
    assert entry["before"]["translated"] == "编出来的"

    assert (await client.post(f"genres/changes/{entry['id']}/revert")).status_code == 204
    restored = await repo.get_tag_translation(free.id)
    assert restored is not None and (restored.translated, restored.manual) == ("编出来的", False)
