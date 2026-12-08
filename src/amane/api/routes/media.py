from collections.abc import Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

import structlog
from fastapi import APIRouter, HTTPException, Query, Response

from ...db.models import MediaFile, MediaFileStatus, MediaSortField, SortOrder
from ...media.nfo_backup import RestoreOutcome, restore_nfo_backup
from ...parsing import ContentType, Mosaic
from ...utils.path import nfc_path
from ..deps import RepoDep, RuntimeDep
from ..models import (
    MediaBatchDeleteRequest,
    MediaBatchDeleteResponse,
    MediaBatchRestoreNfoRequest,
    MediaBatchRestoreNfoResponse,
    MediaFileResponse,
    MediaFileUpdateRequest,
    MediaListResponse,
    to_media_file_response,
)
from ..support.metadata_filters import require_known_definition

if TYPE_CHECKING:
    from ...db.repo_types import MediaFileUpdates
    from ...db.repository import Repository

logger = structlog.get_logger()

router = APIRouter(prefix="/media", tags=["media"])


async def _phase_responses(repo: Repository, items: Sequence[MediaFile]) -> list[MediaFileResponse]:
    """文件行的有码 / 无码取自所属条目类型, 因此要批量补一次条目类型."""
    types = await repo.content_types_by_metadata_ids([m.metadata_id for m in items if m.metadata_id is not None])
    return [to_media_file_response(m, types.get(m.metadata_id) if m.metadata_id is not None else None) for m in items]


@router.get("")
async def list_media(
    repo: RepoDep,
    status: Annotated[MediaFileStatus | None, Query(description="Filter by media file status")] = None,
    search: Annotated[str | None, Query(description="Search by path or number")] = None,
    library_id: Annotated[int | None, Query(description="Filter by owning library")] = None,
    has_subtitle: Annotated[bool | None, Query(description="Filter by subtitle marker")] = None,
    mosaic: Annotated[Mosaic | None, Query(description="Filter by mosaic marker")] = None,
    uncensored: Annotated[
        bool | None, Query(description="Filter by uncensored (own marker or uncensored number content type)")
    ] = None,
    definition: Annotated[
        str | None, Query(description="Filter by definition (8K/4K/1440p/1080p/720p/480p; SD/HD aliases)")
    ] = None,
    content_type: Annotated[ContentType | None, Query(description="Filter by owning number content type")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort_by: Annotated[MediaSortField, Query(description="Sort field")] = MediaSortField.UPDATED_AT,
    order: Annotated[SortOrder, Query(description="Sort order")] = SortOrder.DESC,
) -> MediaListResponse:
    definition = require_known_definition(definition)
    status_filter = [status] if status is not None else None
    items = await repo.list_media_files(
        status_filter,
        limit,
        offset,
        search,
        library_id,
        sort_by,
        order,
        has_subtitle=has_subtitle,
        mosaic=mosaic,
        uncensored=uncensored,
        definition=definition,
        content_type=content_type,
    )
    total = await repo.count_media_files(
        status=status_filter,
        search=search,
        library_id=library_id,
        has_subtitle=has_subtitle,
        mosaic=mosaic,
        uncensored=uncensored,
        definition=definition,
        content_type=content_type,
    )
    return MediaListResponse(items=await _phase_responses(repo, items), total=total)


@router.post("/batch/delete")
async def batch_delete_media(req: MediaBatchDeleteRequest, repo: RepoDep) -> MediaBatchDeleteResponse:
    """批量删除媒体文件记录; 不存在的 id 计入 missing 而不是报错."""
    deleted, missing = await repo.batch_delete_media_files(req.ids)
    logger.info("media files batch deleted", deleted=deleted, missing=missing)
    return MediaBatchDeleteResponse(deleted=deleted, missing=missing)


@router.post("/batch/restore-nfo")
async def batch_restore_nfo(
    req: MediaBatchRestoreNfoRequest, repo: RepoDep, runtime: RuntimeDep
) -> MediaBatchRestoreNfoResponse:
    """按视频当前路径找备份; 视频整理后搬离了原目录时备份留在原处, 这里找不到."""
    files = await repo.list_media_files(ids=req.ids, limit=None)
    found = {f.id for f in files}
    result = MediaBatchRestoreNfoResponse(
        restored=[],
        no_backup=[],
        ambiguous=[],
        failed=[],
        missing=[i for i in dict.fromkeys(req.ids) if i not in found],
    )
    buckets = {
        RestoreOutcome.RESTORED: result.restored,
        RestoreOutcome.NO_BACKUP: result.no_backup,
        RestoreOutcome.AMBIGUOUS: result.ambiguous,
        RestoreOutcome.FAILED: result.failed,
    }
    # 测试模式下被挪走的 NFO 存放在所属库根的 .amane_undo 里.
    roots = {lib.id: Path(lib.path) for lib in await repo.list_libraries()}
    # 与同库的整理 / 删除 / 撤回互斥 (测试模式下还原会写账本): 任务持锁时返回 409, 不排队等待.
    locks = [await runtime.library_locks.get(lib_id) for lib_id in sorted({f.library_id for f in files})]
    if any(lock.locked() for lock in locks):
        raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试")
    async with AsyncExitStack() as stack:
        for lock in locks:
            await stack.enter_async_context(lock)
        for media in files:
            if media.id is None:
                continue
            outcome = await restore_nfo_backup(Path(media.path), library_root=roots.get(media.library_id))
            buckets[outcome].append(media.id)
    logger.info(
        "nfo backups restored",
        restored=len(result.restored),
        no_backup=len(result.no_backup),
        ambiguous=len(result.ambiguous),
        failed=len(result.failed),
    )
    return result


@router.get("/{media_id}")
async def get_media(media_id: int, repo: RepoDep) -> MediaFileResponse:
    media = await repo.get_media_file(media_id)
    if media is None:
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    return (await _phase_responses(repo, [media]))[0]


@router.patch("/{media_id}")
async def update_media(media_id: int, req: MediaFileUpdateRequest, repo: RepoDep) -> MediaFileResponse:
    updates = cast("MediaFileUpdates", req.model_dump(exclude_unset=True))
    if not updates:
        raise HTTPException(status_code=422, detail="没有需要修改的字段")
    if "path" in updates:
        original = await repo.get_media_file(media_id)
        if original is None:
            raise HTTPException(status_code=404, detail="媒体文件不存在")
        if nfc_path(updates["path"]) != original.path:
            updates["size"] = None
    media = await repo.update_media_file(media_id, **updates)
    if media is None:
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    logger.info("media file updated", media_id=media_id, fields=list(updates.keys()))
    return (await _phase_responses(repo, [media]))[0]


@router.delete("/{media_id}", status_code=204)
async def delete_media(media_id: int, repo: RepoDep):
    deleted = await repo.delete_media_file(media_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    logger.info("media file deleted", media_id=media_id)
    return Response(status_code=204)
