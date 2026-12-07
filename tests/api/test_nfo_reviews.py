"""/nfo-reviews: 列出判定记录与人工选定取值."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import NfoFieldReview, NfoReviewStatus, TaskType
from amane.enums import MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _seed(repo: Repository) -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata("ABC-123", title="中文标题", tags=["巨乳"], runtime=120)
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="中文标题",
                online_value="日本語",
                evidence={"dmm": "日本語"},
            ),
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TAGS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["巨乳"],
                online_value=["单体作品"],
            ),
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.RUNTIME,
                status=NfoReviewStatus.LLM,
                nfo_value=120,
                online_value=110,
                confidence=0.9,
                reason="多站一致",
            ),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {row.review.field: row.review.id for row in rows if row.review.id is not None}


@pytest.mark.asyncio(loop_scope="function")
async def test_list_and_resolve(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    metadata_id, ids = await _seed(repo)
    library = await repo.create_library(name="auto", path="/lib", auto_organize=True)
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/ABC-123.mp4", metadata_id=metadata_id)

    pending = (await client.get("nfo-reviews", params={"status": "pending"})).json()
    assert pending["total"] == 2
    assert {item["field"] for item in pending["items"]} == {"title", "tags"}
    assert pending["items"][0]["number"] == "ABC-123"

    # 合并: 网上值在前; 手动写入随之锁定字段; 自动整理的库入队整理以重写 NFO.
    resp = await client.post(f"nfo-reviews/{ids[MetadataField.TAGS]}/resolve", json={"choice": "union"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["review"]["status"] == "manual"
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media.id]
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    assert meta.tags == ["单体作品", "巨乳"]
    assert "tags" in meta.locked_fields

    resp = await client.post(
        f"nfo-reviews/{ids[MetadataField.TITLE]}/resolve", json={"choice": "custom", "value": "人工标题"}
    )
    assert resp.status_code == 200
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "人工标题"

    # 已由大模型判定的记录也可以改判.
    resp = await client.post(f"nfo-reviews/{ids[MetadataField.RUNTIME]}/resolve", json={"choice": "online"})
    assert resp.status_code == 200
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.runtime == 110

    assert (await client.get("nfo-reviews", params={"status": "pending"})).json()["total"] == 0
    assert (await client.get("nfo-reviews")).json()["total"] == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rejects_invalid(client: AsyncClient, repo: Repository) -> None:
    _, ids = await _seed(repo)
    cases = [
        (999999, {"choice": "nfo"}, 404),
        (ids[MetadataField.TITLE], {"choice": "custom"}, 422),
        (ids[MetadataField.TITLE], {"choice": "nfo", "value": "x"}, 422),
        (ids[MetadataField.TITLE], {"choice": "maybe"}, 422),
        # 单值字段不能合并.
        (ids[MetadataField.TITLE], {"choice": "union"}, 422),
        # 自填值的类型须与字段一致.
        (ids[MetadataField.RUNTIME], {"choice": "custom", "value": "两小时"}, 422),
        (ids[MetadataField.TAGS], {"choice": "custom", "value": "巨乳"}, 422),
    ]
    for review_id, body, status in cases:
        resp = await client.post(f"nfo-reviews/{review_id}/resolve", json=body)
        assert resp.status_code == status, (review_id, body, resp.text)

    assert (await client.get("nfo-reviews", params={"status": "bogus"})).status_code == 422
    assert (await client.get("nfo-reviews", params={"limit": 0})).status_code == 422
    # 失败的请求不改动记录.
    assert (await client.get("nfo-reviews", params={"status": "pending"})).json()["total"] == 2
