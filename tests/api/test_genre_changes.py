"""(fork) 经接口改分类映射 / 标签译名: 有记录、能撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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
    assert (entry["log"], entry["actor"], entry["change"], entry["before"]) == ("genre_mapping", "ui", "added", None)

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


async def test_reverting_an_overwritten_mapping_is_refused(client: AsyncClient, repo: Repository) -> None:
    key = genre_key("编出来的写法")
    body = {"source_name": "编出来的写法", "action": "map", "code": CHEER}
    assert (await client.put("genres/mappings", json=body)).status_code == 204
    [first] = (await client.get("genres/changes")).json()
    assert (
        await client.put("genres/mappings", json={"source_name": "编出来的写法", "action": "attr"})
    ).status_code == 204

    assert (await client.post(f"genres/changes/{first['id']}/revert")).status_code == 409
    assert (await repo.get_genre_mappings([key]))[key].code is None


async def test_reverting_an_overwritten_translation_is_refused(client: AsyncClient, repo: Repository) -> None:
    row = await repo.add_tag_translation("编出来のもの", "编出来的", Language.ZH_CN)
    assert row.id is not None
    assert (await client.patch(f"tag-translations/{row.id}", json={"translated": "第一次"})).status_code == 200
    [first] = (await client.get("genres/changes")).json()
    assert (await client.patch(f"tag-translations/{row.id}", json={"translated": "第二次"})).status_code == 200

    assert (await client.post(f"genres/changes/{first['id']}/revert")).status_code == 409
    after = await repo.get_tag_translation(row.id)
    assert after is not None and after.translated == "第二次"


async def test_translation_log_before_is_read_with_the_write(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接口读过之后别处又改了: 记录里的「改前」是写之前那一刻的值."""
    row = await repo.add_tag_translation("编出来のもの", "编出来的", Language.ZH_CN)
    assert row.id is not None
    read = repo.get_tag_translation

    async def read_then_change(translation_id: int) -> Any:
        found = await read(translation_id)
        await repo.set_tag_translation(translation_id, "中途改的")
        return found

    monkeypatch.setattr(repo, "get_tag_translation", read_then_change)
    assert (await client.patch(f"tag-translations/{row.id}", json={"translated": "最后"})).status_code == 200
    [entry] = (await client.get("genres/changes")).json()
    assert entry["before"]["translated"] == "中途改的"


@pytest.mark.parametrize("when", ["before_request", "during_request"])
async def test_reverting_an_overwritten_display_name_is_refused(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """(Q432, Q37) 显示名之后又改过 (含接口读过之后才改): 撤回回 409, 不盖掉后来的名字."""
    assert (await client.put(f"genres/{CHEER}/name", json={"zh_cn": "第一次"})).status_code == 200
    [first] = (await client.get("genres/changes")).json()
    if when == "before_request":
        await repo.set_genre_name_override(CHEER, "第二次", None)
    else:
        read = repo.list_genre_name_overrides
        changed = False

        async def read_then_change() -> Any:
            nonlocal changed
            found = await read()
            if not changed:
                changed = True
                await repo.set_genre_name_override(CHEER, "第二次", None)
            return found

        monkeypatch.setattr(repo, "list_genre_name_overrides", read_then_change)

    assert (await client.post(f"genres/changes/{first['id']}/revert")).status_code == 409
    monkeypatch.undo()
    assert (await repo.list_genre_name_overrides())[CHEER] == ("第二次", None)
