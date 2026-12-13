"""落盘前确认: 汇总整理时会被搁置的未决项, 以及封面待审的处理."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ...db.models import ImageReview, ImageReviewResolution, ImageReviewStatus, UnresolvedKind
from ...db.repo_types import WriteMode
from ...db.repos import ImageReviewRow
from ...handlers.unresolved import gate_kinds
from ..deps import ConfigDep, RepoDep
from ..models.unresolved_reviews import (
    ActorFieldResolveResponse,
    ImageCandidate,
    ImageReviewAction,
    ImageReviewItem,
    ImageReviewListResponse,
    ImageReviewResolveRequest,
    ImageReviewResolveResponse,
    UnresolvedFilm,
    UnresolvedItemResponse,
    UnresolvedListResponse,
    UnresolvedSummaryResponse,
)

router = APIRouter(prefix="/reviews", tags=["reviews"])


@router.get("/unresolved")
async def list_unresolved(
    repo: RepoDep,
    config: ConfigDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> UnresolvedListResponse:
    """有未决项的影片 (按番号排序, 分页) 与顶部汇总; 只算 ``nfo.gate_kinds`` 里会挡落盘的类别."""
    kinds = gate_kinds(config.hot.nfo.gate_kinds)
    summary = await repo.unresolved_summary(kinds)
    page, total = await repo.page_unresolved_metadata(kinds, offset=offset, limit=limit)
    items = await repo.unresolved_items([row[0] for row in page], kinds)
    films = [
        UnresolvedFilm(
            metadata_id=metadata_id,
            number=number,
            title=title,
            items=[
                UnresolvedItemResponse(
                    kind=item.kind, detail=item.detail, tab=item.tab, ref_id=item.ref_id, subject=item.subject
                )
                for item in items.get(metadata_id, [])
            ],
        )
        for metadata_id, number, title in page
    ]
    return UnresolvedListResponse(
        summary=UnresolvedSummaryResponse(
            blocked_films=summary.blocked_films,
            ready_films=summary.ready_films,
            by_kind=summary.by_kind,
            gate_kinds=sorted(kinds, key=lambda k: list(UnresolvedKind).index(k)),
        ),
        films=films,
        total=total,
    )


@router.post("/actor-field/{review_id}/resolve")
async def resolve_actor_field_review(review_id: int, repo: RepoDep) -> ActorFieldResolveResponse:
    """确认演员字段待审「保留库里现值」: 结案, 之后的演员刮削不再重开这一行."""
    row = await repo.resolve_actor_field_review(review_id)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条演员字段待审")
    return ActorFieldResolveResponse(id=review_id, status=row.status.value)


def _image_item(row: ImageReviewRow) -> ImageReviewItem:
    review = row.review
    assert review.id is not None
    return ImageReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=row.number,
        title=row.title,
        kind=review.kind,
        status=review.status,
        resolution=review.resolution,
        reason=review.reason,
        candidates=[ImageCandidate.model_validate(c) for c in review.candidates],
        chosen_url=review.chosen_url,
        updated_at=review.updated_at,
    )


@router.get("/images")
async def list_image_reviews(
    repo: RepoDep,
    status: ImageReviewStatus | None = ImageReviewStatus.PENDING,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ImageReviewListResponse:
    rows, total = await repo.page_image_reviews(status=status, offset=offset, limit=limit)
    return ImageReviewListResponse(items=[_image_item(row) for row in rows], total=total)


def _chosen(review: ImageReview, url: str | None) -> str:
    if not url:
        raise HTTPException(status_code=422, detail="选定封面要给出候选的网址")
    allowed = {c.get("url") for c in review.candidates if c.get("role") != "local"}
    if url not in allowed:
        raise HTTPException(status_code=422, detail="这个网址不在候选里")
    return url


@router.post("/images/{review_id}/resolve")
async def resolve_image_review(
    review_id: int, req: ImageReviewResolveRequest, repo: RepoDep
) -> ImageReviewResolveResponse:
    """选定一张封面 (写进影片并锁定封面字段), 或保持现状; 两者都结案."""
    review = await repo.get_image_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="没有这条封面待审")
    if review.status is ImageReviewStatus.RESOLVED:
        raise HTTPException(status_code=409, detail="这条封面待审已处理")
    if req.action is ImageReviewAction.KEEP:
        row = await repo.settle_image_review(review_id, ImageReviewResolution.KEPT)
    else:
        url = _chosen(review, req.url)
        metadata = await repo.get_metadata(review.metadata_id)
        if metadata is None:
            raise HTTPException(status_code=404, detail="影片不存在")
        rest = [u for u in metadata.thumb_urls if u != url]
        # 手动写入: 封面字段随之锁定, 之后的重刮不再换掉这张.
        await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, thumb_urls=[url, *rest])
        row = await repo.settle_image_review(review_id, ImageReviewResolution.CHOSEN, chosen_url=url)
    assert row is not None
    return ImageReviewResolveResponse(id=review_id, status=row.status, resolution=row.resolution)
