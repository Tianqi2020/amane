"""旧 NFO 导入的冲突审核: 列出判定记录, 人工选定取值."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus, TaskType
from ...db.repo_types import WriteMode
from ...db.repos import NfoReviewRow
from ...handlers.legacy_nfo import chosen_value, metadata_update
from ...handlers.models import OrganizePayload
from ..deps import RepoDep
from ..models.nfo_reviews import (
    NfoReviewItem,
    NfoReviewListResponse,
    NfoReviewResolveRequest,
    NfoReviewResolveResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/nfo-reviews", tags=["nfo-reviews"])


def _item(review: NfoFieldReview, number: str, title: str | None) -> NfoReviewItem:
    assert review.id is not None
    return NfoReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=number,
        title=title,
        field=review.field,
        status=review.status,
        choice=review.choice,
        nfo_value=review.nfo_value,
        online_value=review.online_value,
        evidence=review.evidence,
        confidence=review.confidence,
        reason=review.reason,
        updated_at=review.updated_at,
    )


def _row_item(row: NfoReviewRow) -> NfoReviewItem:
    return _item(row.review, row.number, row.title)


@router.get("")
async def list_nfo_reviews(
    repo: RepoDep,
    status: NfoReviewStatus | None = None,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> NfoReviewListResponse:
    rows, total = await repo.list_nfo_reviews(status=status, metadata_id=metadata_id, offset=offset, limit=limit)
    return NfoReviewListResponse(items=[_row_item(row) for row in rows], total=total)


@router.post("/{review_id}/resolve")
async def resolve_nfo_review(review_id: int, req: NfoReviewResolveRequest, repo: RepoDep) -> NfoReviewResolveResponse:
    """写入选定值 (手动写入, 字段随之锁定) 并记为人工判定.

    已判定过的记录也可以改判. 所在库开启自动整理时为该条目的文件入队整理, 以重写 NFO.
    """
    review = await repo.get_nfo_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="判定记录不存在")
    if req.choice is NfoReviewChoice.CUSTOM:
        assert req.value is not None
        value = req.value
    else:
        if review.nfo_value is None or review.online_value is None:
            raise HTTPException(status_code=409, detail="判定记录缺少候选值")
        try:
            value = chosen_value(req.choice, review.nfo_value, review.online_value)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    try:
        updates = metadata_update(review.field, value)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    metadata = await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, **updates)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    resolved = await repo.mark_nfo_review_manual(review_id, req.choice)
    if resolved is None:
        raise HTTPException(status_code=404, detail="判定记录不存在")

    organize_ids: list[int] = []
    for media in await repo.get_media_by_metadata_id(review.metadata_id):
        library = await repo.get_library(media.library_id)
        if library is None or not library.auto_organize or media.id is None:
            continue
        task = await repo.create_task(
            TaskType.ORGANIZE, OrganizePayload(library_id=media.library_id, media_file_ids=[media.id])
        )
        assert task.id is not None
        organize_ids.append(task.id)
    logger.info(
        "nfo review resolved",
        review_id=review_id,
        field=str(review.field),
        choice=str(req.choice),
        organize_tasks=organize_ids,
    )
    return NfoReviewResolveResponse(
        review=_item(resolved, metadata.number, metadata.title), organize_task_ids=organize_ids
    )
