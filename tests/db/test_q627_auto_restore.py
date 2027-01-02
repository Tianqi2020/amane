"""(fork, Q627) 处理过的审核行被程序改回待审后, 输入改回原样时原结论自动回来; 用户撤销过的改回不再重做."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import (
    RULE_REASON_PREFIX,
    RULE_REVIEW_MALE,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    MetadataField,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    SeriesFolderResolution,
    SeriesFolderReviewStatus,
)
from amane.db.repos.image_reviews import ImageFinding

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_KIND = ImageReviewKind.LOW_RESOLUTION


async def _restore_last(repo: Repository) -> None:
    records, _ = await repo.list_undo_records(kind="review_reopened", limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


async def _found(repo: Repository, metadata_id: int, url: str) -> None:
    await repo.replace_image_reviews(metadata_id, [ImageFinding(_KIND, "r", [{"url": url}])], checked={_KIND})


async def _image(repo: Repository) -> tuple[int, int]:
    """一行已由用户保留的封面待审."""
    meta = await repo.upsert_metadata(number="AB-2")
    assert meta.id is not None
    await _found(repo, meta.id, "a")
    row = (await repo.pending_image_reviews(meta.id))[0]
    assert row.id is not None
    await repo.settle_image_review(row.id, ImageReviewResolution.KEPT)
    return meta.id, row.id


async def _image_state(repo: Repository, review_id: int) -> tuple[ImageReviewStatus, ImageReviewResolution | None]:
    got = await repo.get_image_review(review_id)
    assert got is not None
    return got.status, got.resolution


async def test_image_conclusion_returns_when_findings_return(repo: Repository) -> None:
    metadata_id, review_id = await _image(repo)
    await _found(repo, metadata_id, "b")

    await _found(repo, metadata_id, "a")

    assert await _image_state(repo, review_id) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEPT)


async def test_image_reopen_undone_by_user_is_not_redone(repo: Repository) -> None:
    metadata_id, review_id = await _image(repo)
    await _found(repo, metadata_id, "b")
    await _restore_last(repo)

    await _found(repo, metadata_id, "b")

    assert await _image_state(repo, review_id) == (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEPT)


async def _actor_review(repo: Repository) -> int:
    meta = await repo.upsert_metadata(number="AB-3")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=meta.id,
                field=MetadataField.ACTORS,
                status=NfoReviewStatus.LLM,
                choice=NfoReviewChoice.ONLINE,
                confidence=0.9,
                reason="大模型定",
                evidence={"nfo": "甲"},
            )
        ],
    )
    return meta.id


async def _sync_male(repo: Repository, metadata_id: int, *, male: bool) -> None:
    review = NfoFieldReview(
        metadata_id=metadata_id,
        field=MetadataField.ACTORS,
        status=NfoReviewStatus.PENDING,
        reason=f"{RULE_REASON_PREFIX} {RULE_REVIEW_MALE} 有男演员",
        evidence={"male": "乙"},
    )
    await repo.sync_rule_reviews(metadata_id, [review] if male else [], managed={MetadataField.ACTORS})


async def _actor_state(repo: Repository, metadata_id: int) -> tuple[object, ...]:
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id)
    got = rows[0].review
    return got.status, got.choice, got.confidence, got.reason, got.evidence


_CONCLUDED = (NfoReviewStatus.LLM, NfoReviewChoice.ONLINE, 0.9, "大模型定", {"nfo": "甲"})


async def test_actor_field_conclusion_returns_when_rule_stops_reporting(repo: Repository) -> None:
    metadata_id = await _actor_review(repo)
    await _sync_male(repo, metadata_id, male=True)

    await _sync_male(repo, metadata_id, male=False)

    assert await _actor_state(repo, metadata_id) == _CONCLUDED


async def test_actor_field_reopen_undone_by_user_is_not_redone(repo: Repository) -> None:
    metadata_id = await _actor_review(repo)
    await _sync_male(repo, metadata_id, male=True)
    await _restore_last(repo)

    await _sync_male(repo, metadata_id, male=True)

    assert await _actor_state(repo, metadata_id) == _CONCLUDED


async def test_series_folder_approval_returns_with_the_approved_series(repo: Repository, tmp_path: Path) -> None:
    library = await repo.create_library(name="lib", path=str(tmp_path))
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=str(tmp_path / "AB-1.mp4"))
    meta = await repo.upsert_metadata(number="AB-1")
    assert media.id is not None and meta.id is not None
    review = await repo.hold_series_folder(media.id, meta.id, "甲", "乙", None, None)
    assert review.id is not None
    await repo.resolve_series_folder(review.id, SeriesFolderResolution.ACCEPT_NEW, "乙")
    await repo.hold_series_folder(media.id, meta.id, "甲", "丙", None, None)

    got = await repo.hold_series_folder(media.id, meta.id, "甲", "乙", None, None)

    assert (got.status, got.resolution, got.approved_series) == (
        SeriesFolderReviewStatus.RESOLVED,
        SeriesFolderResolution.ACCEPT_NEW,
        "乙",
    )
