"""整理前的重复影片检查: 库里已有同番号同版本的文件时暂不整理, 记待确认项, 由人工决定."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from ..db.models import DuplicateResolution, DuplicateReviewStatus, MediaFile, Metadata
from ..library import TrashBatch, move_to_trash, undo_trash
from ..library.rules import is_in_reserved_dir
from ..organize.duplicates import are_duplicates
from ..organize.subtitles import discover_subtitles
from ..parsing import MosaicNature
from ..utils.threads import existing_disk_path

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..db.models import Library
    from ..db.repository import Repository


async def library_versions_of(repo: Repository) -> dict[int, MosaicNature | None]:
    """各库的本库版本 (``Library.default_mosaic``), 一次取齐."""
    return {lib.id: lib.default_mosaic for lib in await repo.list_libraries() if lib.id is not None}


async def find_duplicates(repo: Repository, media_file: MediaFile, metadata: Metadata) -> list[MediaFile]:
    """库里 (所有媒体库) 与 ``media_file`` 重复的已有文件, 按 id 升序.

    已有文件须仍在磁盘上、不在保留目录, 且自己不处于待确认的重复审核: 同一批里两个新文件只拦下其中一个.
    已经以 ``KEEP_BOTH`` 批准过与 ``media_file`` 并存的文件不再算重复, 使整理已有文件时不反向拦下.
    """
    assert media_file.id is not None and metadata.id is not None
    found: list[MediaFile] = []
    library_versions = await library_versions_of(repo)
    for other in await repo.list_duplicate_candidates(metadata.id, media_file.id):
        if other.id is None or is_in_reserved_dir(Path(other.path)):
            continue
        if await existing_disk_path(Path(other.path)) is None:
            continue
        if not await asyncio.to_thread(are_duplicates, media_file, other, metadata.content_type, library_versions):
            continue
        approved = await repo.get_duplicate_review_by_media(other.id)
        if (
            approved is not None
            and approved.resolution is DuplicateResolution.KEEP_BOTH
            and media_file.id in (approved.approved_other_ids or [])
        ):
            continue
        found.append(other)
    return found


async def duplicate_gate(repo: Repository, media_file: MediaFile, metadata: Metadata) -> MediaFile | None:
    """None 表示可以整理. 有重复且未获批准时记下待确认项, 返回库里已有的那份 (候选中 id 最小的).

    之前拦下的文件在已有文件消失后再整理, 记录随之记为 ``SOURCE_CHANGED``;
    「两个都留」只对批准时的候选有效, 之后出现新的重复就重新拦下.
    """
    assert media_file.id is not None and metadata.id is not None
    duplicates = await find_duplicates(repo, media_file, metadata)
    review = await repo.get_duplicate_review_by_media(media_file.id)
    if not duplicates:
        if review is not None and review.status is DuplicateReviewStatus.PENDING:
            assert review.id is not None
            await repo.resolve_duplicate(review.id, DuplicateResolution.SOURCE_CHANGED)
        return None
    if (
        review is not None
        and review.status is DuplicateReviewStatus.RESOLVED
        and review.resolution is DuplicateResolution.KEEP_BOTH
        and {d.id for d in duplicates} <= set(review.approved_other_ids or [])
    ):
        return None
    first = duplicates[0]
    assert first.id is not None
    await repo.hold_duplicate(media_file.id, first.id, metadata.id, media_file.path, first.path)
    return first


def _trash_sync(video: Path, subtitles: Sequence[Path], batch: TrashBatch, library_root: Path) -> Path:
    moved: list[tuple[Path, Path]] = []
    try:
        moved.extend((move_to_trash(source, batch, library_root), source) for source in (video, *subtitles))
    except OSError:
        for trashed, original in reversed(moved):
            undo_trash(trashed, original, library_root=library_root)
        raise
    return moved[0][0]


async def trash_media_file(media: MediaFile, library: Library, batch: TrashBatch) -> Path:
    """把视频及与之配套的外挂字幕移入所在库根的回收目录, 返回视频的新位置.

    任一文件移动失败时已移走的放回原位, 抛 ``OSError``. 视频不在磁盘上抛 ``FileNotFoundError``.
    """
    video = await existing_disk_path(Path(media.path))
    if video is None:
        raise FileNotFoundError(media.path)
    subtitles = await discover_subtitles(video, library.subtitle_extensions)
    return await asyncio.to_thread(_trash_sync, video, subtitles, batch, Path(library.path))
