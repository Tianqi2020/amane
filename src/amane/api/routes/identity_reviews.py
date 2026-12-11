"""身份审核: 列出旧 NFO 与网上差别很大、没能确认视频是不是刮到的这部片而被搁置整理的文件, 人工确认."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...aggregate.reconcile import DifferenceReason
from ...db.models import IdentityResolution, IdentityReview, IdentityReviewKind, IdentityReviewStatus
from ...db.repos import IdentityReviewRow
from ...handlers.duration_review import enqueue_organize_for_files
from ...handlers.models import OrganizePayload
from ..deps import RepoDep
from ..models.identity_reviews import (
    IdentityAction,
    IdentityDifference,
    IdentityResolveRequest,
    IdentityResolveResponse,
    IdentityReviewItem,
    IdentityReviewListResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/identity-reviews", tags=["identity-reviews"])


def _item(review: IdentityReview, *, number: str, title: str | None, path: str) -> IdentityReviewItem:
    assert review.id is not None
    return IdentityReviewItem(
        id=review.id,
        media_file_id=review.media_file_id,
        metadata_id=review.metadata_id,
        kind=review.kind,
        number=number,
        title=title,
        path=path,
        status=review.status,
        resolution=review.resolution,
        verdict=review.verdict,
        confidence=review.confidence,
        reason=review.reason,
        file_duration=review.file_duration,
        difference_reasons=list(review.difference_reasons),
        differences=[IdentityDifference.model_validate(d) for d in review.differences if not d.get("context")],
        updated_at=review.updated_at,
    )


def _row_item(row: IdentityReviewRow) -> IdentityReviewItem:
    return _item(row.review, number=row.number, title=row.title, path=row.path)


@router.get("")
async def list_identity_reviews(
    repo: RepoDep,
    status: IdentityReviewStatus | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> IdentityReviewListResponse:
    rows, total = await repo.list_identity_reviews(status=status, offset=offset, limit=limit)
    return IdentityReviewListResponse(items=[_row_item(row) for row in rows], total=total)


@router.post("/{review_id}/resolve")
async def resolve_identity_review(
    review_id: int, req: IdentityResolveRequest, repo: RepoDep
) -> IdentityResolveResponse:
    """确认视频就是这部片 (或确认片长不符可以接受): 记为已确认; 所在的库开了自动整理时补排整理.

    旧 NFO 审核 (``kind=nfo``): 提交这一个文件的整理任务. 片长不符 (``kind=duration``): 为这份副本 (多段 CD 合计) 里还没整理的
    全部文件补排整理, 已有排队整理任务的不重复排. 排出的整理任务仍过整理处理器里的门卡: 同一个文件另一种审核还待确认就照样被拦.
    确认只管本条审核: 之后影片换了、或标称 / 实际片长与确认时不同, 片长不符会重新转回待审.

    「不是这部片」没有对应操作: 文件保持搁置, 请手动改番号后重新刮削 (重新刮削判定为同一部时待审随之清掉).
    已处理的项返回 409.
    """
    review = await repo.get_identity_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    media = await repo.get_media_file(review.media_file_id)
    metadata = await repo.get_metadata(review.metadata_id)
    if media is None or media.id is None or metadata is None:
        raise HTTPException(status_code=404, detail="影片或文件不存在")
    if review.status is not IdentityReviewStatus.PENDING:
        raise HTTPException(status_code=409, detail="该项已处理")
    assert req.action is IdentityAction.SAME
    resolved = await repo.resolve_identity(review_id, IdentityResolution.CONFIRMED)
    if resolved is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    if str(DifferenceReason.WITNESS_CONFLICT) in (review.difference_reasons or []):
        # 用户在「用户文件与一部分来源不是同一部」上确认视频就是网上那部: 扣着不用的站 (held) 改记 released, 之后刮削不再扣.
        released = await repo.release_held_snapshots(review.metadata_id, reason="用户在身份待审上确认视频就是网上那部")
        logger.info("held sources released by user", review_id=review_id, sites=released)

    task_ids: list[int] = []
    library = await repo.get_library(media.library_id)
    if review.kind is IdentityReviewKind.DURATION:
        # 片长不符是一份副本的问题: 整理这份副本里还没整理的全部文件 (门卡仍在: 同时有待确认的旧 NFO 审核的文件照样被拦).
        task_ids = await enqueue_organize_for_files(
            repo, await repo.duration_group_files(media.id), group_id=review.group_id
        )  # 放行后的整理回到拦下它的那一组
    elif library is not None and library.auto_organize:
        for task, _reused in await repo.enqueue_organize(
            OrganizePayload(library_id=media.library_id, media_file_ids=[media.id]),
            group_id=review.group_id,  # 放行后的整理回到拦下它的那一组
        ):
            assert task.id is not None
            task_ids.append(task.id)
    logger.info("identity review resolved", review_id=review_id, action=str(req.action), organize_tasks=task_ids)
    return IdentityResolveResponse(
        review=_item(resolved, number=metadata.number, title=metadata.title, path=media.path),
        organize_task_ids=task_ids,
    )
