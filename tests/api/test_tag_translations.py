"""/tag-translations HTTP 接线: 列表、改译名, 以及分类页给标签改名时译名表跟着改."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.enums import Language

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_list_search_and_paging(client: AsyncClient, repo: Repository) -> None:
    for source, translated in [("ハーレム", "后宫"), ("中出し", "内射"), ("ミニ系", "娇小")]:
        await repo.add_tag_translation(source, translated, Language.ZH_CN)

    everything = (await client.get("tag-translations")).json()
    assert everything["total"] == 3
    assert {i["source"] for i in everything["items"]} == {"ハーレム", "中出し", "ミニ系"}
    assert all(i["manual"] is False and i["target_lang"] == "zh_cn" for i in everything["items"])

    by_translated = (await client.get("tag-translations", params={"search": "内射"})).json()
    assert [i["source"] for i in by_translated["items"]] == ["中出し"]
    by_source = (await client.get("tag-translations", params={"search": "ミニ"})).json()
    assert [i["translated"] for i in by_source["items"]] == ["娇小"]
    assert (await client.get("tag-translations", params={"search": "没有"})).json() == {"items": [], "total": 0}

    page = (await client.get("tag-translations", params={"offset": 1, "limit": 1})).json()
    assert len(page["items"]) == 1 and page["total"] == 3
    assert (await client.get("tag-translations", params={"limit": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_changes_translation_and_library_tags(client: AsyncClient, repo: Repository) -> None:
    row = await repo.add_tag_translation("まぼろし", "后宫", Language.ZH_CN)
    first = await repo.upsert_metadata("TTA-1", tags=["后宫", "剧情"])
    second = await repo.upsert_metadata("TTA-2", tags=["后宫"])
    await repo.upsert_metadata("TTA-3", tags=["剧情"])
    assert first.id is not None

    resp = await client.patch(f"tag-translations/{row.id}", json={"translated": " 后宫物 "})
    assert resp.status_code == 200
    body = resp.json()
    assert body["item"]["translated"] == "后宫物" and body["item"]["manual"] is True
    assert body["changed_metadata"] == 2
    # 库里改了标签的两部片要同步 NFO: 一条 NFO_FIELD_SYNC, 改名为「后宫 → 后宫物」.
    assert len(body["sync_task_ids"]) == 1
    task = await repo.get_task(body["sync_task_ids"][0])
    assert task is not None and task.type == TaskType.NFO_FIELD_SYNC
    assert task.payload["renames"] == [{"kind": "tag", "old": "后宫", "new": "后宫物", "extra": []}]
    assert sorted(task.payload["metadata_ids"]) == sorted(m for m in [first.id, second.id] if m is not None)

    for number, expected in [("TTA-1", ["后宫物", "剧情"]), ("TTA-2", ["后宫物"]), ("TTA-3", ["剧情"])]:
        film = await repo.get_metadata_by_number(number)
        assert film is not None and film.tags == expected

    listed = (await client.get("tag-translations")).json()["items"]
    assert [(i["source"], i["translated"], i["manual"]) for i in listed] == [("まぼろし", "后宫物", True)]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("translation_id", "body", "status"),
    [
        pytest.param(9999, {"translated": "x"}, 404, id="不存在"),
        pytest.param(None, {"translated": "   "}, 400, id="全是空白"),
        pytest.param(None, {"translated": ""}, 422, id="空串"),
        pytest.param(None, {}, 422, id="缺字段"),
    ],
)
async def test_patch_rejects_bad_input(
    client: AsyncClient, repo: Repository, translation_id: int | None, body: dict[str, str], status: int
) -> None:
    row = await repo.add_tag_translation("まぼろし", "后宫", Language.ZH_CN)
    target = row.id if translation_id is None else translation_id
    assert (await client.patch(f"tag-translations/{target}", json=body)).status_code == status
    listed = (await client.get("tag-translations")).json()["items"]
    assert [i["translated"] for i in listed] == ["后宫"]


@pytest.mark.asyncio(loop_scope="function")
async def test_renaming_tag_on_facet_page_updates_translation_row(client: AsyncClient, repo: Repository) -> None:
    await repo.add_tag_translation("ハーレム", "后宫", Language.ZH_CN)
    await repo.add_tag_translation("ミニ系", "娇小", Language.ZH_CN)
    await repo.upsert_metadata("TTA-9", tags=["后宫", "娇小"])
    tag_id = next(
        i["id"]
        for i in (await client.get("facets/tag", params={"search": "后宫"})).json()["items"]
        if i["name"] == "后宫"
    )

    renamed = await client.patch(f"facets/tag/{tag_id}", json={"name": "后宫物"})
    assert renamed.status_code == 200

    rows = {i["source"]: i for i in (await client.get("tag-translations")).json()["items"]}
    assert rows["ハーレム"]["translated"] == "后宫物" and rows["ハーレム"]["manual"] is True
    assert rows["ミニ系"]["translated"] == "娇小" and rows["ミニ系"]["manual"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_follows_library_tag_with_different_glyphs(client: AsyncClient, repo: Repository) -> None:
    """库里早有繁体写法的标签, 译名表里是简体写法 (比对键相同): 改译名仍要改到库里的标签并提交 NFO 同步."""
    row = await repo.add_tag_translation("まぼろし", "痴汉", Language.ZH_CN)
    await repo.upsert_metadata("TTA-K1", tags=["痴漢"])
    await repo.upsert_metadata("TTA-K2", tags=["痴汉", "剧情"])  # 写库归一回库里已有的「痴漢」

    resp = await client.patch(f"tag-translations/{row.id}", json={"translated": "色狼"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["changed_metadata"] == 2 and len(body["sync_task_ids"]) == 1
    task = await repo.get_task(body["sync_task_ids"][0])
    assert task is not None
    assert [(r["old"], r["new"]) for r in task.payload["renames"]] == [("痴漢", "色狼")]
    for number, expected in [("TTA-K1", ["色狼"]), ("TTA-K2", ["色狼", "剧情"])]:
        film = await repo.get_metadata_by_number(number)
        assert film is not None and film.tags == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_translation_follow_failure_does_not_block_nfo_sync(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分类页改名后译名表跟随失败: 改名仍成功, NFO 同步照常提交."""

    async def boom(self: Repository, old_name: str, new_name: str) -> list[object]:
        raise RuntimeError("db busy")

    monkeypatch.setattr(type(repo), "follow_tag_translation_rename", boom)
    await repo.upsert_metadata("TTA-F1", tags=["后宫"])
    tag_id = next(i["id"] for i in (await client.get("facets/tag", params={"search": "后宫"})).json()["items"])
    before = len((await client.get("tasks")).json()["items"])

    assert (await client.patch(f"facets/tag/{tag_id}", json={"name": "后宫物"})).status_code == 200

    items = (await client.get("tasks")).json()["items"]
    assert len(items) == before + 1 and any(i["type"] == "nfo_field_sync" for i in items)


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_of_a_table_genre_is_refused(client: AsyncClient, repo: Repository) -> None:
    """(fork) 类别表 / 种子有结论的原文以它为准."""
    row = await repo.add_tag_translation("ハーレム", "后宫", Language.ZH_CN)
    assert (await client.patch(f"tag-translations/{row.id}", json={"translated": "后宫物"})).status_code == 409
