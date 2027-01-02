"""系列文件夹审核: 列出整理时被拦下的文件, 人工放行."""

from pathlib import Path
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ...aggregate.stale import current_sources
from ...db.models import (
    MediaFile,
    Metadata,
    SeriesFolderResolution,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
    SortOrder,
)
from ...db.repo_types import WriteMode
from ...db.repos import SeriesFolderReviewRow
from ...db.review_sort import SeriesFolderReviewSortField
from ...handlers.models import OrganizePayload
from ...handlers.series_folder import current_mismatched_folder, folder_name_for
from ...operator_context import refuse_unattended_organize  # (fork)
from ...organize.series_folder import folder_key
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
        for site, data in current_sources(raw).items()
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
    sort: SeriesFolderReviewSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> SeriesFolderReviewListResponse:
    rows, total = await repo.list_series_folder_reviews(
        status=status, offset=offset, limit=limit, sort=sort, order=order
    )
    return SeriesFolderReviewListResponse(items=[_row_item(row) for row in rows], total=total)


def _conflict(detail: str, review: SeriesFolderReview, metadata: Metadata, media: MediaFile) -> JSONResponse:
    body = SeriesFolderMismatchResponse(
        detail=detail,
        review=_item(review, number=metadata.number, title=metadata.title, path=media.path, raw=metadata.raw),
    )
    return JSONResponse(status_code=409, content=body.model_dump(mode="json"))


async def _refresh_and_conflict(
    detail: str, repo: RepoDep, metadata: Metadata, media: MediaFile, folder: str
) -> JSONResponse:
    """按当前元数据刷新待确认项的快照, 再返回 409."""
    assert media.id is not None and metadata.id is not None
    refreshed = await repo.hold_series_folder(
        media.id, metadata.id, folder, metadata.series, metadata.studio, metadata.publisher
    )
    return _conflict(detail, refreshed, metadata, media)


async def _stale_conflict(
    repo: RepoDep, review: SeriesFolderReview, metadata: Metadata, media: MediaFile, library_root: Path
) -> JSONResponse | None:
    """待确认项与当前文件 / 条目对不上时的 409 (不写元数据, 不入队); 对得上返回 None."""
    assert review.id is not None
    if review.status is not SeriesFolderReviewStatus.PENDING:
        return _conflict("该项已处理", review, metadata, media)
    folder = await current_mismatched_folder(repo, Path(media.path), metadata, library_root)
    if folder is None:
        resolved = await repo.resolve_series_folder(review.id, SeriesFolderResolution.SOURCE_CHANGED)
        return _conflict("已无需确认", resolved or review, metadata, media)
    if media.metadata_id != review.metadata_id or folder_key(folder) != folder_key(review.folder_name):
        return await _refresh_and_conflict("情况已变化, 请重新确认", repo, metadata, media, folder)
    return None


@router.post(
    "/{review_id}/resolve",
    response_model=SeriesFolderResolveResponse,
    responses={409: {"model": SeriesFolderMismatchResponse, "description": "待确认项已过期, 或仍与文件夹不一致"}},
)
async def resolve_series_folder_review(
    review_id: int, req: SeriesFolderResolveRequest, repo: RepoDep
) -> SeriesFolderResolveResponse | JSONResponse:
    """放行被拦下的文件并为它入队整理 (不看库的自动整理开关: 这条本来就是整理时被拦下的).

    ``keep_folder`` 把系列写为文件夹名; ``accept_new`` 记下批准的名字 (``folder_name_for``);
    ``recheck`` 按当前元数据重算, 一致才放行. 处理前先核对待确认项仍与文件 / 条目相符, 不符则 409.
    """
    review = await repo.get_series_folder_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    media = await repo.get_media_file(review.media_file_id)
    if media is None or media.id is None or media.metadata_id is None:
        raise HTTPException(status_code=404, detail="影片或文件不存在")
    metadata = await repo.get_metadata(media.metadata_id)
    library = await repo.get_library(media.library_id)
    if metadata is None or metadata.id is None:
        raise HTTPException(status_code=404, detail="影片或文件不存在")
    if library is None:
        raise HTTPException(status_code=404, detail="媒体库不存在")
    library_root = Path(library.root_for(media.path))
    if library.auto_organize:  # (fork, Q505) 处理完会接着排整理
        refuse_unattended_organize()

    match req.action:
        case SeriesFolderAction.KEEP_FOLDER:
            stale = await _stale_conflict(repo, review, metadata, media, library_root)
            if stale is not None:
                return stale
            async with repo.series_folder_review_record(review_id, metadata.id):  # (fork, Q592) 可在修改记录里撤销
                updated = await repo.update_metadata(metadata.id, mode=WriteMode.MANUAL, series=review.folder_name, undo=False)
                if updated is None:
                    raise HTTPException(status_code=404, detail="影片不存在")
                resolved = await repo.resolve_series_folder(review_id, SeriesFolderResolution.KEEP_FOLDER)
        case SeriesFolderAction.ACCEPT_NEW:
            stale = await _stale_conflict(repo, review, metadata, media, library_root)
            if stale is not None:
                return stale
            name = folder_name_for(metadata)
            if name is None:
                return _conflict("系列, 制作商, 发行商都为空, 不能以新系列为准", review, metadata, media)
            if req.expected is not None and folder_key(req.expected) != folder_key(name):
                folder = (
                    await current_mismatched_folder(repo, Path(media.path), metadata, library_root)
                    or review.folder_name
                )
                return await _refresh_and_conflict("系列已变化, 请重新确认", repo, metadata, media, folder)
            async with repo.series_folder_review_record(review_id, metadata.id):  # (fork, Q592)
                resolved = await repo.resolve_series_folder(
                    review_id, SeriesFolderResolution.ACCEPT_NEW, approved_series=name
                )
        case SeriesFolderAction.RECHECK:
            folder = await current_mismatched_folder(repo, Path(media.path), metadata, library_root)
            if folder is not None:
                if review.status is SeriesFolderReviewStatus.PENDING:
                    return await _refresh_and_conflict("系列文件夹仍与系列不一致", repo, metadata, media, folder)
                return _conflict("系列文件夹仍与系列不一致", review, metadata, media)
            resolved = await repo.resolve_series_folder(review_id, SeriesFolderResolution.SOURCE_CHANGED)
    if resolved is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")

    # 整理只由用户本人发起 (Q130): 所在库开了自动整理才接着排, 否则只提示用户自己发起.
    organize_manual = not library.auto_organize
    organize_ids: list[int] = []
    if not organize_manual:
        organize = await repo.enqueue_organize(
            OrganizePayload(library_id=media.library_id, media_file_ids=[media.id]),
            group_id=review.group_id,  # 放行后的整理回到拦下它的那一组
        )
        organize_ids = [t.id for t, _reused in organize if t.id is not None]
    logger.info(
        "series folder review resolved",
        review_id=review_id,
        action=str(req.action),
        organize_tasks=organize_ids,
        organize_manual=organize_manual,
    )
    return SeriesFolderResolveResponse(
        review=_item(resolved, number=metadata.number, title=metadata.title, path=media.path, raw=metadata.raw),
        organize_task_ids=organize_ids,
        organize_manual=organize_manual,
    )
