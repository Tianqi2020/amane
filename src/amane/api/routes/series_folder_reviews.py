"""系列文件夹审核: 列出整理时被拦下的文件, 人工放行."""

from pathlib import Path
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ...db.models import SeriesFolderResolution, SeriesFolderReview, SeriesFolderReviewStatus, TaskType
from ...db.repo_types import WriteMode
from ...db.repos import SeriesFolderReviewRow
from ...handlers.models import OrganizePayload
from ...handlers.series_folder import mismatched_folder
from ..deps import RepoDep
from ..models.series_folder_reviews import (
    SeriesFolderAction,
    SeriesFolderMismatchResponse,
    SeriesFolderResolveRequest,
    SeriesFolderResolveResponse,
    SeriesFolderReviewItem,
    SeriesFolderReviewListResponse,
    SourceSeriesInfo,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/series-folder-reviews", tags=["series-folder-reviews"])


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _sources(raw: dict[str, dict[str, Any]]) -> dict[str, SourceSeriesInfo]:
    return {
        site: SourceSeriesInfo(
            series=_text(data.get("series")),
            studio=_text(data.get("studio")),
            publisher=_text(data.get("publisher")),
            title=_text(data.get("title")),
        )
        for site, data in raw.items()
    }


def _item(
    review: SeriesFolderReview, *, number: str, title: str | None, path: str, raw: dict[str, dict[str, Any]]
) -> SeriesFolderReviewItem:
    assert review.id is not None
    return SeriesFolderReviewItem(
        id=review.id,
        media_file_id=review.media_file_id,
        metadata_id=review.metadata_id,
        number=number,
        title=title,
        path=path,
        folder_name=review.folder_name,
        series=review.series,
        studio=review.studio,
        publisher=review.publisher,
        status=review.status,
        resolution=review.resolution,
        approved_series=review.approved_series,
        sources=_sources(raw),
        updated_at=review.updated_at,
    )


def _row_item(row: SeriesFolderReviewRow) -> SeriesFolderReviewItem:
    return _item(row.review, number=row.number, title=row.title, path=row.path, raw=row.raw)


@router.get("")
async def list_series_folder_reviews(
    repo: RepoDep,
    status: SeriesFolderReviewStatus | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> SeriesFolderReviewListResponse:
    rows, total = await repo.list_series_folder_reviews(status=status, offset=offset, limit=limit)
    return SeriesFolderReviewListResponse(items=[_row_item(row) for row in rows], total=total)


@router.post(
    "/{review_id}/resolve",
    response_model=SeriesFolderResolveResponse,
    responses={409: {"model": SeriesFolderMismatchResponse, "description": "系列仍与文件夹不一致, 或新系列为空"}},
)
async def resolve_series_folder_review(
    review_id: int, req: SeriesFolderResolveRequest, repo: RepoDep
) -> SeriesFolderResolveResponse | JSONResponse:
    """放行被拦下的文件并为它入队整理 (不看库的自动整理开关: 这条本来就是整理时被拦下的).

    ``keep_folder`` 把系列写为文件夹名; ``accept_new`` 记下批准的系列值;
    ``recheck`` 按当前元数据重算, 一致才放行, 否则 409.
    """
    review = await repo.get_series_folder_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    metadata = await repo.get_metadata(review.metadata_id)
    media = await repo.get_media_file(review.media_file_id)
    if metadata is None or media is None or media.id is None:
        raise HTTPException(status_code=404, detail="影片或文件不存在")

    match req.action:
        case SeriesFolderAction.KEEP_FOLDER:
            updated = await repo.update_metadata(metadata.id or 0, mode=WriteMode.MANUAL, series=review.folder_name)
            if updated is None:
                raise HTTPException(status_code=404, detail="影片不存在")
            resolved = await repo.resolve_series_folder(review_id, SeriesFolderResolution.KEEP_FOLDER)
        case SeriesFolderAction.ACCEPT_NEW:
            if not metadata.series:
                raise HTTPException(status_code=409, detail="新系列为空, 不能以新系列为准")
            resolved = await repo.resolve_series_folder(
                review_id, SeriesFolderResolution.ACCEPT_NEW, approved_series=metadata.series
            )
        case SeriesFolderAction.RECHECK:
            library = await repo.get_library(media.library_id)
            if library is None:
                raise HTTPException(status_code=404, detail="媒体库不存在")
            folder = mismatched_folder(Path(media.path), metadata, Path(library.path))
            if folder is not None:
                refreshed = review
                if review.status is SeriesFolderReviewStatus.PENDING:
                    refreshed = await repo.hold_series_folder(
                        media.id, metadata.id or 0, folder, metadata.series, metadata.studio, metadata.publisher
                    )
                body = SeriesFolderMismatchResponse(
                    detail="系列文件夹仍与系列不一致",
                    review=_item(
                        refreshed, number=metadata.number, title=metadata.title, path=media.path, raw=metadata.raw
                    ),
                )
                return JSONResponse(status_code=409, content=body.model_dump(mode="json"))
            resolved = await repo.resolve_series_folder(review_id, SeriesFolderResolution.SOURCE_CHANGED)
    if resolved is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")

    task = await repo.create_task(
        TaskType.ORGANIZE, OrganizePayload(library_id=media.library_id, media_file_ids=[media.id])
    )
    assert task.id is not None
    logger.info("series folder review resolved", review_id=review_id, action=str(req.action), organize_task=task.id)
    return SeriesFolderResolveResponse(
        review=_item(resolved, number=metadata.number, title=metadata.title, path=media.path, raw=metadata.raw),
        organize_task_ids=[task.id],
    )
