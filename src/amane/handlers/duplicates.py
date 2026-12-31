"""整理前的重复影片检查: 库里已有同番号同版本 (或内容明显不同) 的文件时暂不整理, 记待确认项, 由人工决定."""

import asyncio
import os
import unicodedata
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import structlog

from ..db.models import DuplicateResolution, DuplicateReviewStatus, MediaFile, Metadata
from ..db.repos import DuplicateAlreadyResolved
from ..library import (
    MEDIA_EXTENSIONS,
    TrashBatch,
    fsops,
    move_to_trash,
    op_intents,
    prune_empty_dirs,
    same_path,
    undo_trash,
)
from ..library.rules import is_in_reserved_dir
from ..library.scan import LibraryFileKind, LibraryScan
from ..observability import current as current_recorder
from ..organize.duplicates import are_duplicates, file_version, web_runtimes_of
from ..organize.multi_version import exclusive_subtitles, owner_stem
from ..organize.subtitles import discover_subtitles
from ..parsing.file_info import extract_number
from ..utils.path import path_is_under
from ..utils.settle import settle_before_cancel
from ..utils.threads import existing_disk_path

logger = structlog.get_logger()

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..db.models import DuplicateReview, Library
    from ..db.repository import Repository


class DuplicateSource(Protocol):
    """(fork) ``find_duplicates`` 要读的几样; 整库推演用一次读齐的那份, 不逐部查库."""

    async def list_libraries(self) -> Sequence[Library]: ...
    async def list_duplicate_candidates(self, metadata_id: int, exclude_media_file_id: int) -> list[MediaFile]: ...
    async def get_duplicate_review_by_media(self, media_file_id: int) -> DuplicateReview | None: ...


async def _inline[T](call: Callable[[], T]) -> T:
    return call()


async def find_duplicates(
    repo: DuplicateSource,
    media_file: MediaFile,
    metadata: Metadata,
    *,
    disk: bool = True,
    also_held: frozenset[int] | set[int] = frozenset(),
) -> list[MediaFile]:
    """库里 (所有媒体库) 与 ``media_file`` 重复的已有文件, 按 id 升序.

    已有文件须仍在磁盘上、不在保留目录, 且自己不处于待确认的重复审核: 同一批里两个新文件只拦下其中一个.
    已经以 ``KEEP_BOTH`` 批准过与 ``media_file`` 并存的文件不再算重复, 使整理已有文件时不反向拦下.

    (fork) ``disk=False`` 给落盘前确认页用: 同一套规则, 但只看库里的记录, 不读盘; ``also_held`` 是按整理顺序推演出的、会先被拦下的文件.
    """
    assert media_file.id is not None and metadata.id is not None
    found: list[MediaFile] = []
    trailer_patterns = {lib.id: lib.trailer_pattern for lib in await repo.list_libraries() if lib.id is not None}
    # 只看库里记录时是纯计算: 不进线程, 整库推演几千部省下的切换要一秒多.
    run = asyncio.to_thread if disk else _inline
    media_version = await run(
        partial(
            file_version,
            media_file,
            metadata.content_type,
            trailer_patterns.get(media_file.library_id),
            disk=disk,
        )
    )
    web_runtimes = web_runtimes_of(metadata.raw)  # 库里网上刮到的各商品片长: 内容比对的参照
    for other in await repo.list_duplicate_candidates(metadata.id, media_file.id):
        if other.id is None or other.id in also_held or is_in_reserved_dir(Path(other.path)):
            continue
        if disk and await existing_disk_path(Path(other.path)) is None:
            continue
        if not await run(
            partial(
                are_duplicates,
                media_file,
                other,
                metadata.content_type,
                trailer_patterns,
                media_version,
                web_runtimes=web_runtimes,
                disk=disk,
            )
        ):
            continue
        approved = await repo.get_duplicate_review_by_media(other.id)
        if (
            approved is not None
            and approved.resolution is DuplicateResolution.KEEP_BOTH
            and media_file.id in (approved.approved_other_ids or [])
        ):
            continue
        found.append(other)
    # (fork) 查重只认 Amane 写的 NFO 与实测时长: 日志写出本文件的版本与来源 (``nfo`` = Amane 写的 NFO), 便于核对
    log = logger.info if disk else logger.debug  # 整库推演一次几千部, 不逐部刷日志
    log(
        "duplicate check",
        media_file_id=media_file.id,
        metadata_id=metadata.id,
        version=str(media_version.version),
        version_source=str(media_version.source),
        duplicates=len(found),
    )
    return found


async def duplicate_gate(repo: Repository, media_file: MediaFile, metadata: Metadata) -> MediaFile | None:
    """None 表示可以整理. 有重复且未获批准时记下待确认项, 返回库里已有的那份 (候选中 id 最小的).

    之前拦下的文件在已有文件消失后再整理, 记录随之记为 ``SOURCE_CHANGED``;
    「两个都留」只对批准时的候选有效, 之后出现新的重复就重新拦下.

    (fork) 查重期间这条审核被处理 (或文件记录已删) 时抛 ``DuplicateAlreadyResolved``: 这一轮不整理, 下次按最新状态重算.
    """
    assert media_file.id is not None and metadata.id is not None
    since = datetime.now(UTC)  # (fork) 查重要读盘, 期间用户可能在审核页处理掉这一条
    duplicates = await find_duplicates(repo, media_file, metadata)
    review = await repo.get_duplicate_review_by_media(media_file.id)
    if not duplicates:
        if review is not None and review.status is DuplicateReviewStatus.PENDING:
            assert review.id is not None
            await repo.resolve_duplicate(review.id, DuplicateResolution.SOURCE_CHANGED, only_pending=True)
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
    try:
        await repo.hold_duplicate(media_file.id, first.id, metadata.id, media_file.path, first.path, since=since)
    except DuplicateAlreadyResolved:
        # (fork) 用户已处理: 审核行不动; 查重结果是处理前算的, 不能当「重复」报: 除非批准并存覆盖了全部候选, 原样抛给调用方
        latest = await repo.get_duplicate_review_by_media(media_file.id)
        if (
            latest is not None
            and latest.resolution is DuplicateResolution.KEEP_BOTH
            and {d.id for d in duplicates} <= set(latest.approved_other_ids or [])
        ):
            return None
        raise
    return first


async def register_duplicates(repo: Repository, metadata: Metadata) -> list[int]:
    """(fork) 刮削 / 重算采用之后就把库内重复登记进待确认的重复审核 (不等到整理时才发现): 这部片绑定的每个文件按整理时同一套规则
    (``duplicate_gate``: 同番号同版本、内容不明显不同、已有文件还在磁盘上) 查一遍. 文件按 id 从大到小查, 同一批里两份相同的只拦下较新的那份
    (``find_duplicates`` 不把已待确认的当候选); 不再重复的待确认项记为 ``SOURCE_CHANGED``. 返回被拦下的文件 id."""
    if metadata.id is None:
        return []
    held: list[int] = []
    for media_file in sorted(await repo.get_media_by_metadata_id(metadata.id), key=lambda m: m.id or 0, reverse=True):
        if media_file.id is None or is_in_reserved_dir(Path(media_file.path)):
            continue
        if await existing_disk_path(Path(media_file.path)) is None:
            continue
        try:
            existing = await duplicate_gate(repo, media_file, metadata)
        except DuplicateAlreadyResolved:  # (fork)
            current_recorder().info(
                "duplicate review handled during the check, not registered; recomputed next time",
                media_file_id=media_file.id,
                number=metadata.number,
            )
            continue
        if existing is not None:
            held.append(media_file.id)
    return held


def _trash_sync(
    video: Path, subtitles: Sequence[Path], batch: TrashBatch, library_root: Path, done: list[tuple[Path, Path]]
) -> Path:
    moved: list[tuple[Path, Path]] = []
    try:
        moved.extend((move_to_trash(source, batch, library_root), source) for source in (video, *subtitles))
    except OSError as exc:
        stuck = [undo_trash(trashed, original, library_root=library_root) for trashed, original in reversed(moved)]
        if left := [message for message in stuck if message]:  # (fork) 放不回的写进错误
            raise OSError(f"{exc}; {'; '.join(left)}") from exc
        raise
    done.extend((source, trashed) for trashed, source in moved)
    return moved[0][0]


def _number_folder(video: Path, library_root: Path, number: str | None, scan: LibraryScan) -> Path | None:
    """视频所在的番号文件夹, 满足整体回收的磁盘与路径条件时返回, 否则 None; 文件行是否独占由调用方判定."""
    folder = video.parent
    if not number or folder.is_symlink() or same_path(folder, library_root) or not path_is_under(folder, library_root):
        return None
    if is_in_reserved_dir(folder):
        return None
    if not _named_after(folder.name, number):
        return None
    video_name = _fold(video.name)
    mine = extract_number(video.name)
    # 预告片、黑名单与小于最小视频大小的文件按库的扫描规则不算视频, 随文件夹一并回收.
    for current, _dirs, names in os.walk(folder):
        for name in names:
            if _is_foreign(name, mine):  # (fork) 别的番号的字幕 / NFO / 图片: 不属于这份视频, 不整个搬走
                return None
            if scan.classify(Path(current) / name) is LibraryFileKind.MEDIA and not (
                same_path(Path(current), folder) and _fold(name) == video_name
            ):
                return None
    return folder


_SIDE_SUFFIXES = frozenset({".nfo", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})
_ART_TAILS = ("-poster", "-thumb", "-fanart", "-trailer")


def _is_foreign(name: str, number: str | None) -> bool:
    """(fork) 名字认得出是别的番号的附属文件 (字幕、NFO、图片)."""
    path = Path(name)
    stem = path.stem
    tail = next((t for t in _ART_TAILS if stem.casefold().endswith(t)), "")
    if number is None or not (tail or path.suffix.casefold() in _SIDE_SUFFIXES):
        return False
    other = extract_number(f"{stem.removesuffix(stem[len(stem) - len(tail) :])}{path.suffix}")
    return other is not None and other.casefold() != number.casefold()


def _own_files(video: Path, subtitles: Sequence[Path], extensions: Sequence[str]) -> list[Path]:
    """(fork) 同文件夹还有别的视频时, 随这份视频回收的: 只属于它的字幕与按它的名字命名的 NFO / 图片 / 缩略图轨;
    共用字幕与按番号 / 文件夹命名的文件留给别的视频."""
    if not video.parent.is_dir():
        return list(subtitles)
    names = [c.name for c in video.parent.iterdir() if c.is_file()]
    videos = [
        n for n in names if Path(n).suffix.lower() in MEDIA_EXTENSIONS and not Path(n).stem.lower().endswith("-trailer")
    ]
    if len(videos) < 2:
        return list(subtitles)
    exts = {e.lower() for e in extensions}
    wanted = set(exclusive_subtitles([s.name for s in subtitles], video.name, videos, exts))
    stems = [Path(n).stem for n in videos]
    shared = {video.parent.name.casefold(), (extract_number(video.name) or "").casefold()}
    companions = [
        n
        for n in names
        if Path(n).suffix.lower() in (".nfo", ".jpg", ".png", ".bif") or Path(n).stem.lower().endswith("-trailer")
        if owner_stem(n, stems) == video.stem and video.stem.casefold() not in shared  # 按番号 / 文件夹命名的留下
    ]
    return [video.parent / n for n in sorted(wanted | set(companions))]


def _named_after(name: str, number: str) -> bool:
    """目录名以番号开头, 且番号后紧跟的不是字母或数字 (``ABC-12`` 不认 ``ABC-123`` 的文件夹)."""
    folded, key = _fold(name), _fold(number)
    if not folded.startswith(key):
        return False
    rest = folded[len(key) :]
    return not rest or not rest[0].isalnum()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _trash_folder_sync(
    video: Path, folder: Path, batch: TrashBatch, library_root: Path, done: list[tuple[Path, Path]]
) -> Path | None:
    """整个文件夹移入回收目录, 返回视频的新位置; 目录跨设备无法改名时返回 None, 由调用方逐个文件挪."""
    try:
        trashed = move_to_trash(folder, batch, library_root)
        done.append((folder, trashed))
        return trashed / video.name
    except OSError as exc:
        if fsops.is_cross_device(exc):
            return None
        raise


def finish_trash() -> None:
    """(fork) 回收与删行都做完 (或回收已整个退回): 清掉意图记录."""
    op_intents.done(op_intents.recording())
    op_intents.record_moves(None)


async def trash_media_file(
    repo: Repository,
    media: MediaFile,
    library: Library,
    batch: TrashBatch,
    *,
    media_extensions: frozenset[str],
    number: str | None = None,
    moved: list[tuple[Path, Path]] | None = None,
) -> Path:
    """把视频移入所在库根的回收目录, 返回视频的新位置.

    视频的父目录是番号文件夹时整个文件夹一并移动 (NFO、图片、剧照、预告片、外挂字幕随之), 条件全部满足才算:
    不是库根且在库根之内、不在保留目录, 目录名以番号 (``number``, 缺省取文件的番号) 开头, 其中 (含子目录)
    没有别的视频 (按 ``media_extensions``), 也没有别的文件行落在其下. 文件夹移走后, 它的父目录 (如系列文件夹)
    因此变空且不是库根则一并删除. 不满足时只移动视频与配套的外挂字幕.

    (fork) ``moved`` 收下实际挪动的 ``(原路径, 现路径)``, 删文件行时记下, 供修改记录搬回.

    任一移动失败时已移走的放回原位, 抛 ``OSError``. 视频不在磁盘上抛 ``FileNotFoundError``.
    """
    video = await existing_disk_path(Path(media.path))
    if video is None:
        raise FileNotFoundError(media.path)
    library_root = Path(library.root_for(video))
    # (fork) 动手前记下, 之后每次挪动都追记; 调用方删掉文件行后调 ``finish_trash``
    op_intents.record_moves(
        op_intents.begin("recycle", media_id=media.id, path=media.path, library_root=str(library_root), moves=[])
    )
    scan = LibraryScan(
        trailer_pattern=library.trailer_pattern,
        blacklist_patterns=library.blacklist_patterns,
        min_file_size=library.min_file_size,
        media_extensions=media_extensions,
    )
    done: list[tuple[Path, Path]] = moved if moved is not None else []
    folder = await asyncio.to_thread(_number_folder, video, library_root, number or media.number, scan)
    if folder is not None:
        others = await repo.list_media_files_under(library.id, str(folder)) if library.id is not None else []
        if all(other.id == media.id for other in others):
            trashed = await settle_before_cancel(
                asyncio.to_thread(_trash_folder_sync, video, folder, batch, library_root, done)
            )
            if trashed is not None:
                await prune_empty_dirs([folder.parent], library_root=library_root)
                return trashed
    subtitles = await discover_subtitles(video, library.subtitle_extensions)
    own = await asyncio.to_thread(_own_files, video, subtitles, library.subtitle_extensions)
    return await settle_before_cancel(asyncio.to_thread(_trash_sync, video, own, batch, library_root, done))
