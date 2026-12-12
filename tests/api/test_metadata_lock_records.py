"""用户加锁的入口都留 ``user_locked_fields`` 记录: 界面接口 PUT /locks (含「全部锁定」的 mark_user)、人工选定、助理工具."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

F = MetadataField


async def _legacy_lock(repo: Repository, metadata_id: int, *fields: str) -> None:
    """没有用户记录的锁 (升级前旧版本导入留下的)."""
    async with repo._session() as session:
        row = await session.get(Metadata, metadata_id)
        assert row is not None
        row.locked_fields = sorted(fields)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_put_locks_records_new_and_marked_fields(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata("API-001", title="t", plot="p")
    assert meta.id is not None
    await _legacy_lock(repo, meta.id, "title", "plot")

    metadata_id = meta.id

    async def user_locks() -> set[str]:
        row = await repo.get_metadata(metadata_id)
        assert row is not None
        return set(row.user_locked_fields)

    plain = await client.put(f"metadata/{meta.id}/locks", json={"fields": ["title", "plot", "studio"]})
    assert plain.status_code == 200 and set(plain.json()["locked_fields"]) == {"title", "plot", "studio"}
    # 整体提交时现有的旧锁不转成用户锁, 只有新增的 studio 记录.
    assert await user_locks() == {"studio"}

    marked = await client.put(
        f"metadata/{meta.id}/locks",
        json={"fields": ["title", "plot", "studio"], "mark_user": ["title", "plot", "studio"]},
    )
    assert marked.status_code == 200
    assert await user_locks() == {"title", "plot", "studio"}

    cleared = await client.put(f"metadata/{meta.id}/locks", json={"fields": []})
    assert cleared.json()["locked_fields"] == [] and await user_locks() == set()


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_nfo_review_records_user_lock(repo: Repository) -> None:
    meta = await repo.upsert_metadata("API-002", title="t")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0, field=F.STUDIO, status=NfoReviewStatus.PENDING, nfo_value="甲", online_value="乙"
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    review_id = rows[0].review.id
    assert review_id is not None

    assert await repo.resolve_nfo_review(review_id, NfoReviewChoice.ONLINE, {"studio": "乙"}) is not None

    got = await repo.get_metadata(meta.id)
    assert got is not None and got.locked_fields == ["studio"] and got.user_locked_fields == ["studio"]
