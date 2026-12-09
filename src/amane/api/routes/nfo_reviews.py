"""旧 NFO 导入的冲突审核: 列出判定记录, 人工选定取值."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException, Query

from ...db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus, TaskType
from ...db.repo_types import WriteMode
from ...db.repos import NfoReviewRow
from ...handlers.legacy_nfo import chosen_value, metadata_update
from ...handlers.models import CacheKind, OrganizePayload, ScrapePayload
from ..deps import RepoDep
from ..models.nfo_reviews import (
    NfoReadjudicateRequest,
    NfoReadjudicateResponse,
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


@router.post("/readjudicate")
async def readjudicate_nfo_reviews(
    req: Annotated[NfoReadjudicateRequest, Body(...)], repo: RepoDep
) -> NfoReadjudicateResponse:
    """把没经过大模型就转了人工的待审条目重新交给大模型裁决.

    挑出字段审核 / 身份审核里「未启用大模型或请求失败」的待审记录 (判定依据见 ``list_unadjudicated_files``),
    对其关联文件提交带旧 NFO 的刮削 (复用各站快照与译文缓存). 重刮时重新裁决, 字段审核整体替换、身份审核刷新或清除.
    大模型已给出结论 (含把握低) 的与人工处理过的不会被选中.
    """
    files = await repo.list_unadjudicated_files(library_id=req.library_id)
    numbers = list(dict.fromkeys(f.number for f in files))
    if req.dry_run or not files:
        return NfoReadjudicateResponse(matched=len(files), numbers=numbers)
    payloads = [
        ScrapePayload(
            number=f.number,
            content_type=f.content_type,
            media_file_id=f.media_id,
            use_cache={CacheKind.metadata, CacheKind.trans},
            legacy_nfo=True,
        )
        for f in files
    ]
    created = await repo.submit_scrape_tasks(payloads)
    task_ids = [task.id for task, _ in created if task.id is not None]
    overwritten = sum(1 for _, was in created if was)
    logger.info("nfo readjudicate submitted", matched=len(files), submitted=len(task_ids), overwritten=overwritten)
    return NfoReadjudicateResponse(
        matched=len(files), numbers=numbers, submitted=len(task_ids), overwritten=overwritten, task_ids=task_ids
    )
