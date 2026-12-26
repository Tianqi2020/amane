from collections import Counter
from collections.abc import AsyncGenerator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

import structlog
from fastapi import APIRouter, HTTPException, Query, Response

from ...db.models import MediaFile, MediaFileStatus, MediaSortField, SortOrder
from ...handlers.duration_review import recheck_after_removal
from ...handlers.file_marks import FileMarksImageOutcome, update_file_marks
from ...handlers.nfo_rating import update_nfo_rating
from ...media.nfo_backup import NfoVersion, RestoreOutcome, nfo_backup_times, restore_nfo_backup
from ...media.nfo_marks import FileMarksNfoOutcome, NfoRatingOutcome
from ...media.watermarks import user_watermark_dir
from ...parsing import ContentType, Mosaic
from ...utils.path import nfc_path
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    FileMarksImageCounts,
    FileMarksNfoCounts,
    MediaBatchDeleteRequest,
    MediaBatchDeleteResponse,
    MediaBatchNfoBackupsResponse,
    MediaBatchRestoreNfoRequest,
    MediaBatchRestoreNfoResponse,
    MediaBatchStereoFormatRequest,
    MediaBatchStereoFormatResponse,
    MediaBatchUpdateFileMarksRequest,
    MediaBatchUpdateFileMarksResponse,
    MediaBatchUpdateNfoRatingRequest,
    MediaBatchUpdateNfoRatingResponse,
    MediaFileResponse,
    MediaFileUpdateRequest,
    MediaListResponse,
    NfoBackupDates,
    NfoRatingCounts,
    to_media_file_response,
)
from ..support.metadata_filters import require_known_definition
from ..support.search_text import SearchText

if TYPE_CHECKING:
    from ...app.runtime import AppRuntime
    from ...db.repo_types import MediaFileUpdates
    from ...db.repository import Repository

logger = structlog.get_logger()

router = APIRouter(prefix="/media", tags=["media"])


async def _phase_responses(repo: Repository, items: Sequence[MediaFile]) -> list[MediaFileResponse]:
    """文件行的有码 / 无码取自所属条目类型, 因此要批量补一次条目类型."""
    ids = [m.metadata_id for m in items if m.metadata_id is not None]
    types = await repo.content_types_by_metadata_ids(ids)
    vr = await repo.vr_by_metadata_ids(ids)
    return [
        to_media_file_response(
            m,
            types.get(m.metadata_id) if m.metadata_id is not None else None,
            is_vr=vr.get(m.metadata_id, False) if m.metadata_id is not None else False,
        )
        for m in items
    ]


@router.get("")
async def list_media(
    repo: RepoDep,
    status: Annotated[MediaFileStatus | None, Query(description="Filter by media file status")] = None,
    search: Annotated[SearchText, Query(description="Search by path or number")] = None,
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
async def batch_delete_media(
    req: MediaBatchDeleteRequest, repo: RepoDep, config: ConfigDep
) -> MediaBatchDeleteResponse:
    """批量删除媒体文件记录; 不存在的 id 计入 missing 而不是报错. 删完重判受影响影片的片长 (副本少了分段)."""
    removed, missing = await repo.batch_delete_media_files(req.ids)
    await recheck_after_removal(repo, config.hot.video_info, removed)
    logger.info("media files batch deleted", deleted=removed.count, missing=missing)
    return MediaBatchDeleteResponse(deleted=removed.count, missing=missing)


@router.post("/batch/nfo-backups")
async def batch_nfo_backups(req: MediaBatchRestoreNfoRequest, repo: RepoDep) -> MediaBatchNfoBackupsResponse:
    """(fork) 还原前查: 两个选项各能还原多少个、备份是哪天的. 只读."""
    times: dict[NfoVersion, list[float]] = {version: [] for version in NfoVersion}
    for media in await repo.list_media_files(ids=req.ids, limit=None):
        found = await nfo_backup_times(Path(media.path))
        for version, stamp in (found or {}).items():
            times[version].append(stamp)

    def dates(stamps: list[float]) -> NfoBackupDates:
        if not stamps:
            return NfoBackupDates()
        return NfoBackupDates(
            files=len(stamps),
            earliest=datetime.fromtimestamp(min(stamps), UTC),
            latest=datetime.fromtimestamp(max(stamps), UTC),
        )

    return MediaBatchNfoBackupsResponse(
        previous=dates(times[NfoVersion.PREVIOUS]), original=dates(times[NfoVersion.ORIGINAL])
    )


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
    libraries = {lib.id: lib for lib in await repo.list_libraries()}
    # 与同库的整理 / 删除 / 撤回互斥 (测试模式下还原会写账本): 任务持锁时返回 409, 不排队等待.
    locks = [await runtime.library_locks.get(lib_id) for lib_id in sorted({f.library_id for f in files})]
    if any(lock.locked() for lock in locks):
        raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试")
    async with AsyncExitStack() as stack:
        for lock in locks:
            await stack.enter_async_context(lock)
        held = await repo.held_media_ids([media.id for media in files])  # (fork) 暂停处理
        result.held = sorted(held)
        for media in files:
            if media.id is None or media.id in held:
                continue
            lib = libraries.get(media.library_id)
            root = Path(lib.root_for(media.path)) if lib is not None else None
            outcome = await restore_nfo_backup(Path(media.path), library_root=root, version=req.version)
            buckets[outcome].append(media.id)
    logger.info(
        "nfo backups restored",
        restored=len(result.restored),
        no_backup=len(result.no_backup),
        ambiguous=len(result.ambiguous),
        failed=len(result.failed),
    )
    return result


@asynccontextmanager
async def _locked_media_files(
    repo: Repository, runtime: AppRuntime, ids: Sequence[int]
) -> AsyncGenerator[tuple[list[MediaFile], list[int]]]:
    """持有涉及的各库的任务锁, 产出 (按请求顺序的存在文件, 不存在的 id).

    任一库有任务持锁时返回 409, 不排队等待.
    """
    # 先只为确定要取哪些库的锁而读一次; 文件行本身取到锁之后再读, 免得等锁期间别的任务改了路径或相位.
    owners = await repo.list_media_files(ids=ids, limit=None)
    library_ids = sorted({f.library_id for f in owners})
    locks = [await runtime.library_locks.get(library_id) for library_id in library_ids]
    if any(lock.locked() for lock in locks):
        raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试")
    async with AsyncExitStack() as stack:
        # 按库 id 升序持有, 与别处同时取多把锁时顺序一致.
        for lock in locks:
            await stack.enter_async_context(lock)
        files = await repo.list_media_files(ids=ids, limit=None)
        by_id = {f.id: f for f in files}
        ordered = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
        missing = [i for i in dict.fromkeys(ids) if i not in by_id]
        yield ordered, missing


@router.post("/batch/update-file-marks")
async def batch_update_file_marks(
    req: MediaBatchUpdateFileMarksRequest, repo: RepoDep, runtime: RuntimeDep
) -> MediaBatchUpdateFileMarksResponse:
    """重新检测字幕与实测视频信息, 就地更新 NFO 的文件相关标签与 poster / thumb 水印; 旧图进可还原的回收批次.

    与涉及的库的整理 / 删除任务互斥: 任一库有任务持锁时返回 409, 不排队等待.
    """
    async with _locked_media_files(repo, runtime, req.ids) as (ordered, missing):
        results = await update_file_marks(
            repo,
            ordered,
            config=runtime.config.hot,
            resource_store=runtime.resource_store,
            web_client=runtime.web_client,
            safe_dirs=runtime.safe_dirs,
            watermark_dir=user_watermark_dir(runtime.config.cold.data_dir),
        )
    nfo = Counter(item.nfo for item in results)
    images = Counter(item.images for item in results)
    nfo_counts = FileMarksNfoCounts(**{k.value: nfo[k] for k in FileMarksNfoOutcome})
    image_counts = FileMarksImageCounts(**{k.value: images[k] for k in FileMarksImageOutcome})
    logger.info(
        "file marks updated", nfo=nfo_counts.model_dump(), images=image_counts.model_dump(), missing=len(missing)
    )
    done = {item.id for item in results}
    held = [media.id for media in ordered if media.id is not None and media.id not in done]  # (fork)
    return MediaBatchUpdateFileMarksResponse(
        results=results, nfo_counts=nfo_counts, image_counts=image_counts, missing=missing, held=held
    )


@router.post("/batch/update-nfo-rating")
async def batch_update_nfo_rating(
    req: MediaBatchUpdateNfoRatingRequest, repo: RepoDep, runtime: RuntimeDep
) -> MediaBatchUpdateNfoRatingResponse:
    """就地把 NFO 的 ``<rating>`` 校正为所属条目的生效分; 只改该元素, 不改数据库与图片.

    与涉及的库的整理 / 删除任务互斥, 并发规则同更新文件标记.
    """
    async with _locked_media_files(repo, runtime, req.ids) as (ordered, missing):
        results = await update_nfo_rating(repo, ordered, config=runtime.config.hot, safe_dirs=runtime.safe_dirs)
    outcomes = Counter(item.nfo for item in results)
    counts = NfoRatingCounts(**{k.value: outcomes[k] for k in NfoRatingOutcome})
    logger.info("nfo rating updated", counts=counts.model_dump(), missing=len(missing))
    done = {item.id for item in results}
    held = [media.id for media in ordered if media.id is not None and media.id not in done]  # (fork)
    return MediaBatchUpdateNfoRatingResponse(results=results, counts=counts, missing=missing, held=held)


@router.post("/batch/stereo-format")
async def batch_set_stereo_format(req: MediaBatchStereoFormatRequest, repo: RepoDep) -> MediaBatchStereoFormatResponse:
    """批量写入手动立体排布并重算有效分辨率; 不存在的 id 计入 missing."""
    result = MediaBatchStereoFormatResponse(updated=[], missing=[])
    for media_id in dict.fromkeys(req.ids):
        if await repo.update_media_file(media_id, stereo_format=req.stereo_format) is None:
            result.missing.append(media_id)
        else:
            result.updated.append(media_id)
    logger.info("media stereo format set", updated=len(result.updated), missing=len(result.missing))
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
            # 换了文件: 旧文件的大小与实测值作废, 下次扫描 / 更新文件标记再读.
            updates["size"] = None
            updates["video_width"] = None
            updates["video_height"] = None
            updates["video_frame_rate"] = None
    media = await repo.update_media_file(media_id, **updates)
    if media is None:
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    logger.info("media file updated", media_id=media_id, fields=list(updates.keys()))
    return (await _phase_responses(repo, [media]))[0]


@router.delete("/{media_id}", status_code=204)
async def delete_media(media_id: int, repo: RepoDep, config: ConfigDep):
    deleted = await repo.delete_media_file(media_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    await recheck_after_removal(repo, config.hot.video_info, deleted)
    logger.info("media file deleted", media_id=media_id)
    return Response(status_code=204)
