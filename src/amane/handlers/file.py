import asyncio
import filecmp
import hashlib
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

import structlog
from PIL import Image

from .. import (
    failures,  # (fork)
    task_issues,  # (fork)
)
from ..aggregate.stills_rescue import round_added_keys  # (fork) 下架片剧照兜底
from ..compilation.overlap import describe as describe_overlap  # (fork) 待弃置
from ..compilation.placement import ApartLibraries, apart_libraries  # (fork) 总集编单独放
from ..concurrency import stall  # (fork, Q425)
from ..concurrency.detached import Stalled  # (fork, Q425)
from ..concurrency.stall import look  # (fork, Q425)
from ..config import HotSettings, NfoConfig, VideoInfoConfig
from ..db.models import INTENT_SIDECARS_PENDING, Library, MediaFile, OrganizeIntent, TaskErrorKind
from ..db.repo_types import RemovedMediaFiles
from ..db.repos import DuplicateAlreadyResolved
from ..db.siblings import folder_label
from ..enum_text import enum_text  # (fork)
from ..enums import ActorGender, DownloadableResource, LinkMode, WatermarkTarget
from ..library import (
    MEDIA_EXTENSIONS,
    LibraryFileKind,
    LibraryScan,
    TrashBatch,
    TrashBatchKind,
    ancestor_dirs,
    fsops,
    move_to_trash,
    outputs,
    prune_empty_dirs,
    undo_trash,
)
from ..library.journal import JournalOp, get_journal
from ..library.outputs import OutputKind, OutputOwner, output_owner, owned_by
from ..library.presence import RootState, confirm_missing, probe_root
from ..library.rules import WORK_LOG_FILENAME, is_in_reserved_dir
from ..lineage.basis import basis_for
from ..localized_names.nfo import NfoView, nfo_view  # (fork) 名称中文版
from ..media import (
    CoverKind,
    ResourceStore,
    allows_poster_crop,
    apply_cover_watermarks_from_info,
    assess_cover,
    crop_poster,
)
from ..media import write_nfo as write_nfo_file
from ..media.archive_still import archive_refs  # (fork) 下架片剧照存档兜底
from ..media.nfo_backup import NfoBackup, NfoBackupOutcome, backup_nfo, nfo_read_only
from ..media.nfo_failure import nfo_backup_failed, undo_failed_nfo
from ..media.pipeline import TRAILER_MAX_BYTES
from ..media.placeholders import size_policy_from_config
from ..media.rejections import release_scope  # (fork)
from ..media.resource_store import VIDEO_KIND, internal_url_hash
from ..media.still_choice import (  # (fork)
    EditionCompare,
    other_edition_keys,
    redrawn_edition_keys,
    with_whole_sets,
)
from ..media.trailer_retention import schedule_trailer_sweep, sweep_test_mode_state
from ..media.video_probe import mediainfo_xml  # (fork)
from ..net.http import WebClient
from ..observability.models import OrganizeConflict, OrganizeConflictReason
from ..observability.provenance import ProvenanceStage
from ..observability.recorder import current as current_recorder
from ..observability.recorder import get_task_id
from ..organize import (
    EXTRAFANART_NAME_TEMPLATE_DEFAULT,
    MoveMode,
    PlaceOutcome,
    ResolvedPaths,
    SubtitleConflict,
    SubtitleFailure,
    TargetState,
    discover_subtitles,
    execute_organize,
    is_rebuildable_pointer,
    place_subtitles,
    render_extrafanart_names,
    render_strm_content,
    resolve_paths,
    target_state,
    video_dest,
)
from ..organize.bif import discover_bif, place_bif  # (fork) 整理时带走 Emby 缩略图轨
from ..organize.duplicates import DuplicateVersion, file_version, nfo_mosaic
from ..organize.legacy_assets import LegacyAssets, LegacyContext, find_legacy_assets, snapshot_titles
from ..organize.link import create_video_link
from ..organize.misfit import is_misfit, is_series_entry
from ..organize.path_templates import (
    missing_template_fields,
    missing_template_fields_error,
    normalize_link_template,
    resolve_companion_paths,
    single_library_series_template_error,
)
from ..organize.worklog import OrganizeWorklog, RemainingFile, WorkResult, pending_has
from ..parsing import (
    ContentType,
    FileInfo,
    Mosaic,
    frame_rate_label,
    media_file_info,
    nfo_definition_label,
)
from ..parsing.version_folders import folder_version
from ..sources.resource_context import resource_context, sites_from_raw
from ..utils.path import is_descendant, nfc_path, path_is_under, path_key
from ..utils.settle import settle_before_cancel, write_in_thread
from ..utils.threads import existing_disk_path, in_thread, path_is_dir, read_in_thread
from ._common import (
    LibraryTaskLocks,
    effective_format3d,
    inherit_scrape,
    record_provenance,
    refresh_external_subtitle,
    stalled_postpone,  # (fork, Q425)
    sync_effective_definition,
)
from .duplicates import duplicate_gate
from .duration_review import recheck_after_removal
from .hot_source import HotSource, log_hot_change
from .identity import identity_gate
from .legacy_cleanup import RunSummary, clean_after_organize
from .missing_files import HoldReason, RemovalBasis, judge_missing
from .models import (
    ORGANIZE_CONFLICT_LIMIT,
    CleanupPayload,
    CleanupResult,
    OrganizePayload,
    OrganizeResult,
)
from .multi_version import planned_video, second_copy_paths
from .protocol import TaskHandler, TaskResult
from .series_folder import series_folder_gate
from .unresolved import describe as describe_unresolved
from .unresolved import enabled_kinds, unresolved_gate

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..media import ResourceStore
    from ..media.placeholders import ResourceKind, SizePolicy
    from ..net.http import WebClient

logger = structlog.get_logger()


ORGANIZE_SHUTDOWN_GRACE = 120.0
"""取消 (关停 / 用户取消) 到来时, 等正在挪动的那个文件做完的上限 (秒)."""


# 整理每个文件开始前比对的设置段: NFO、水印、图片落盘参数与网络栈.
_ORGANIZE_SCOPES = (
    "nfo",
    "watermark",
    "scraping.jpeg_quality",
    "scraping.keep_existing_images",
    "scraping.crop_poster",
    "scraping.poster_ratio",
    "scraping.poster_crop_skip_ratio",
    "network",
)

_DETACHED: dict[int, asyncio.Task[Any]] = {}
"""宽限超时后被丢下继续跑的单文件收尾任务 (media_file_id -> task). 模块级: 设置变更会重建 handler, 实例级会丢.

选它而不是「取消后收尾一直持库锁」: 关停时无限期等一次停住的复制会让应用关不掉. 代价由等待补上:
整理任务开始前、同一文件整理前、测试模式撤回前都先等它们结束 (见 ``wait_detached_organize``).
"""


DETACHED_WAIT_LIMIT = ORGANIZE_SHUTDOWN_GRACE * 5
"""等被丢下的收尾最多这么久 (秒): 一次挂死的网络盘复制不能让之后所有整理与撤回静默挂住."""


class DetachedOrganizeBusyError(RuntimeError):
    """上次被取消的整理仍在收尾, 等待超时."""


async def wait_detached_organize(media_file_id: int | None = None, *, timeout: float = DETACHED_WAIT_LIMIT) -> None:
    """等被丢下的收尾任务结束: 指定文件只等它自己的, 缺省等全部. 超时抛 ``DetachedOrganizeBusyError``, 本任务失败."""
    if media_file_id is not None:
        tasks = [t for mid, t in _DETACHED.items() if mid == media_file_id]
    else:
        tasks = list(_DETACHED.values())
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning("detached organize still finishing, giving up waiting", pending=len(pending), timeout=timeout)
        raise DetachedOrganizeBusyError(f"上次被取消的整理仍在收尾 ({len(pending)} 个文件), 稍后再试")


class _MoveGate:
    """标记一个文件是否已走到「意图已记录、视频即将挪动」: 之后的取消必须等它做完."""

    def __init__(self) -> None:
        self.started = False

    def mark(self) -> None:
        self.started = True


def _consume_exception(task: asyncio.Task[Any]) -> None:
    """被丢下继续跑的收尾任务出错时取走异常, 避免「异常从未被取走」的噪声; 出错已在内部记过日志."""
    if not task.cancelled():
        task.exception()


class IntentWriteError(Exception):
    """挪动之前写意图记录失败: 文件没动, 只算这一个文件失败."""


class IntentOutcome(StrEnum):
    """``reconcile_organize_intent`` 对一条意图记录的处置."""

    COMMITTED = "committed"
    """文件已挪到目标, 路径已补提交; 记录保留为 ``sidecars_pending``, 等补排的整理把附属文件写全才清."""
    PENDING = "pending"
    """记录已是 ``sidecars_pending``, 视频在库记录的位置上: 记录保留, 需要时确保有一个整理在排队补写附属文件."""
    CLEARED = "cleared"
    """确认没挪 / 已提交 / 无从修复, 记录已清."""
    KEPT = "kept"
    """暂时无法判定 (库根不可达、两边内容对不上、提交出错): 记录保留, 下次再对账."""


@write_in_thread
def _unlink_quiet(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


@in_thread
def _same_payload(source: Path, dest: Path, *, check_mtime: bool) -> bool:
    """两边是同一份内容的判据: 大小一致; 「移动」方式再要求修改时间相差不超过 2 秒 (跨卷复制带上了源的时间).

    复制方式只比大小: Linux 上的复制不保留修改时间.
    """
    try:
        src_stat, dest_stat = source.stat(), dest.stat()
    except OSError:
        return False
    if src_stat.st_size != dest_stat.st_size:
        return False
    return not check_mtime or abs(src_stat.st_mtime - dest_stat.st_mtime) <= 2.0


@in_thread
def _is_same_file(source: Path, dest: Path) -> bool | None:
    """两个路径是否指向磁盘上的同一个文件 (大小写不敏感的盘上只差大小写、硬链接等): 绝不能当成两份去删一份.

    判不出 (``samefile`` 出错) 返回 None, 调用方必须当成「可能是同一个」而不删. 路径只差大小写一律算同一个:
    Linux 上挂载的 SMB 盘大小写不敏感, ``normcase`` 挡不住, 宁可保留意图等人核对也不冒删唯一一份的险.
    """
    if os.path.normcase(source.absolute()) == os.path.normcase(dest.absolute()):
        return True
    if str(source.absolute()).casefold() == str(dest.absolute()).casefold():
        return True
    try:
        return source.samefile(dest)
    except OSError:
        return None


@in_thread
def _subtitle_already_placed(source: Path, target: Path, mode: MoveMode) -> bool:
    """「被占用」的字幕目标其实就是这条字幕 (Q98): 硬链接 / 符号链接指向源, 或复制方式下内容逐字节相同.

    复制 / 链接方式的源一直留在源目录, 中断前字幕若已落好, 对账补字幕时会再找到它; 这不是冲突.
    「移动」方式源与目标同在说明另有一份, 照旧当冲突.
    """
    if mode is MoveMode.MOVE:
        return False
    try:
        if source.samefile(target):
            return True
        return mode is MoveMode.COPY and filecmp.cmp(source, target, shallow=False)
    except OSError:
        return False


@in_thread
def _worklog_has(root: Path, *needles: str) -> bool:
    """工作文件里是否已有同时含这几段文字的一行 (被保留的意图每次启动都会对账, 同一条不重复写)."""
    try:
        text = (root / WORK_LOG_FILENAME).read_text(encoding="utf-8-sig")
    except OSError:
        return False
    return any(all(n in line for n in needles) for line in text.splitlines())


def _report_subtitles(
    number: str | None,
    sources: Sequence[Path],
    conflicts: Sequence[SubtitleConflict],
    failed: Sequence[SubtitleFailure],
) -> None:
    """(fork) 没搬成的字幕记进任务结果的「完成但有问题」与告警栏; 这次搬成的把先前的告警撤掉."""
    for item in failed:
        task_issues.warn("字幕没搬成 (视频已整理)", f"{number or ''} {item.source.name}".strip(), item.error)
        failures.item(
            "organize_subtitle",
            item.source,
            "整理时 {n} 个字幕没搬成",
            f"{item.source.name}: {item.error} ({item.source.parent})",
            hint="视频已整理, 字幕还在原处; 排除原因后手动挪到视频旁",
        )
    unplaced = {item.source for item in (*conflicts, *failed)}
    for source in sources:
        if source not in unplaced:
            failures.item_ok("organize_subtitle", source)


@stall.writes  # (fork, Q425)
async def _note_intent_problem(
    intent: OrganizeIntent,
    safe_dirs: Sequence[Path] | None,
    number: str | None,
    note: str,
    *,
    source_library: Library | None,
    always: bool = False,
    data_dir: Path | None = None,  # (fork) 写不进去的行先排队
) -> None:
    """对账出的问题写进去向库根的工作文件 (写失败只记警告).

    与整理一致, 只在源库设了整理去向、或这次是整理到别的库 (工作文件才存在) 时写; ``always`` 时不看这一条 (库内行已不存在、查不到源库,
    恰恰最需要人核对). 同一条 (源 / 目标 / 说明) 已写过就不再写.
    """
    if not always and (
        source_library is None
        or (
            intent.dest_library_id is None
            and (source_library.organize_target_id is None and source_library.misfit_target_id is None)
        )
    ):
        return
    root = Path(intent.library_root)
    if not await path_is_dir(root) or await _worklog_has(root, intent.source_path, intent.dest_path, note):
        return
    if pending_has(data_dir, root, intent.source_path, intent.dest_path, note):  # (fork) 已排队待补
        return
    worklog = OrganizeWorklog(root, safe_dirs, "整理对账", intent.source_path, data_dir)
    await worklog.record(WorkResult.FAILED, number=number, source=intent.source_path, dest=intent.dest_path, note=note)


@stall.writes  # (fork, Q425)
async def _carry_over_subtitles(
    repo: Repository,
    media: MediaFile,
    intent: OrganizeIntent,
    source_library: Library | None,
    dest_library: Library | None,
    safe_dirs: Sequence[Path] | None,
    data_dir: Path | None = None,  # (fork)
) -> None:
    """视频已挪、字幕还留在源目录 (整理被强杀在中途): 把它们按模板落到视频旁.

    补排的整理在目标已就位时从视频新位置找字幕, 找不到留在源目录的那些, 所以要在这里补上.
    按对账时源目录里与源视频同番号的字幕找, 对账若隔了一阵才做, 这期间新放进源目录的同番号字幕也会被一并带走.
    冲突与失败写进去向库根的工作文件 (只记日志会被忽略), 不抛异常.
    """
    if source_library is None or media.metadata_id is None:
        return
    source = Path(intent.source_path)
    try:
        sources = await discover_subtitles(source, source_library.subtitle_extensions)
        if not sources:
            return
        metadata = await repo.get_metadata(media.metadata_id)
        if metadata is None:
            return
        target = dest_library if dest_library is not None else source_library
        # 与正常整理同口径: 按源路径解析文件信息, 分辨率取有效值; 模板里的 {def?} 等依赖它.
        file_info = media_file_info(
            str(source), has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=metadata.content_type
        )
        file_info = replace(file_info, definition=await sync_effective_definition(repo, media, is_vr=metadata.vr))
        actor_genders = await repo.get_film_actor_genders(metadata)
        paths = resolve_paths(
            target,
            metadata,
            ext=Path(media.path).suffix.lstrip("."),
            file_info=file_info,
            source_path=source,
            safe_dirs=safe_dirs,
            actor_genders=actor_genders,
        )
        # 同号两部片撞名时视频落在「番号 (区分)」目录: 链接位置跟着视频走, 不能按未加区分的模板算.
        siblings = await repo.list_metadata_by_number(metadata.number)
        label = folder_label(metadata, siblings) if len(siblings) > 1 else None
        if label is not None and path_key(paths.video.parent) != path_key(Path(media.path).parent):
            shifted = resolve_paths(
                target,
                metadata,
                ext=Path(media.path).suffix.lstrip("."),
                file_info=file_info,
                source_path=source,
                safe_dirs=safe_dirs,
                actor_genders=actor_genders,
                number_dir=f"{metadata.number} ({label})",
            )
            if path_key(shifted.video.parent) == path_key(Path(media.path).parent):
                paths = shifted
        mode = MoveMode(intent.move_mode) if intent.move_mode else MoveMode.MOVE
        failed: list[SubtitleFailure] = []  # (fork)
        conflicts = await place_subtitles(
            sources,
            video_source=source,
            video_dest=Path(media.path),
            library=target,
            metadata=metadata,
            file_info=file_info,
            mode=mode,
            safe_dirs=safe_dirs,
            link_dir=paths.link.parent if paths.link is not None else None,
            link_name=paths.link.stem if paths.link is not None else None,
            actor_genders=actor_genders,
            failed=failed,
        )
    except Exception as exc:
        logger.warning("organize intent: carrying over subtitles failed", media_file_id=media.id, error=str(exc))
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            f"整理中断后补字幕失败: {type(exc).__name__}: {exc}",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )
        return
    # (fork) 上次已经搬过去、源还在 (复制 / 链接方式) 的不算出错.
    failed = [item for item in failed if not await _subtitle_already_placed(item.source, item.target, mode)]
    _report_subtitles(media.number, sources, conflicts, failed)
    for item in failed:
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            f"字幕没搬成: {item.source} -> {item.target}: {item.error}",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )
    for conflict in conflicts:
        if await _subtitle_already_placed(conflict.source, conflict.target, mode):
            continue
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            f"字幕目标已被占用, 未处理: {conflict.source} -> {conflict.target}",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )


async def _ensure_sidecar_organize(repo: Repository, media: MediaFile) -> bool:
    """确保有一个整理在排队补写这个文件的附属文件; 已被排队的整理覆盖时 ``enqueue_organize`` 不新建. 入队失败返回 False.

    对账在启动时自动跑, 不是用户操作: 整理只由用户本人发起 (Q130), 所在库开了自动整理才补排. 没开时不排,
    意图记录 (sidecars_pending) 保留, 工作文件已记「待补」, 用户下次整理这个库时一并补上.
    """
    assert media.id is not None
    try:
        library = await repo.get_library(media.library_id)
        if library is None or not library.auto_organize:
            logger.info("organize follow-up left to user: library auto_organize off", media_file_id=media.id)
            return True
        await repo.enqueue_organize(OrganizePayload(library_id=media.library_id, media_file_ids=[media.id]))
    except Exception as exc:
        task_issues.warn("排附属文件的整理 (下次启动对账再排)", f"文件 {media.id}", exc)  # (fork)
        logger.error(
            "organize follow-up enqueue failed, intent kept", media_file_id=media.id, error=str(exc), exc_info=True
        )
        return False
    return True


async def _root_empty(path: str | Path, library: Library | None, intent: OrganizeIntent) -> bool:
    """(fork) ``path`` 所在的库文件夹是空的: 可能是盘还没挂上, 此时的「不在」不可信."""
    root = library.root_for(path) if library is not None else intent.library_root
    return await asyncio.to_thread(probe_root, root) is RootState.EMPTY


async def _on_disk(path: str | Path, library: Library | None, intent: OrganizeIntent) -> bool | None:
    """(fork) 文件在不在磁盘上; 读不到 (网络盘断开、权限) 为 ``None``, 不能当作不在: 意图一清, 这一行随后会按缺失删掉."""
    root = library.root_for(path) if library is not None else intent.library_root
    report = await confirm_missing({0: str(path)}, root)
    if report.present:
        return True
    return False if report.absent else None


async def _reconcile_pending(
    repo: Repository,
    intent: OrganizeIntent,
    media: MediaFile,
    source_library: Library | None,
    *,
    safe_dirs: Sequence[Path] | None,
    enqueue: bool,
    data_dir: Path | None = None,  # (fork)
) -> IntentOutcome:
    """``sidecars_pending`` 的记录, 视频没有挪到别处 (库记录的位置就是它该在的位置).

    视频在磁盘上已不在: 记录清掉 (工作文件留一行), 库内行交给调用方 / 监控按缺失删, 否则带意图的行谁也删不掉,
    而每次对账又排一个整理, 整理又因源文件不在而失败, 循环下去. 视频在: 记录指回库记录的位置
    (补排的整理写下的新目标作废) 并保留; ``enqueue`` 时确保有一个整理在排队补写附属文件.
    """
    assert media.id is not None
    there = await _on_disk(media.path, source_library, intent)
    if there is None or (not there and await _root_empty(media.path, source_library, intent)):
        logger.warning("organize intent kept, pending file unreadable", media_file_id=media.id, path=media.path)
        return IntentOutcome.KEPT
    if not there:
        logger.warning("organize intent: pending file no longer on disk, cleared", media_file_id=media.id)
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            f"整理被打断后待补附属文件, 但视频已不在 {media.path}: 已清除标记, 库内记录按缺失处理",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )
        await repo.clear_organize_intent(media.id)
        return IntentOutcome.CLEARED
    if path_key(intent.source_path) != path_key(media.path) or path_key(intent.dest_path) != path_key(media.path):
        if path_key(intent.dest_path) == path_key(media.path):
            # 补提交之后、补字幕之前被打断 (取消 / 强杀): 留在源目录的字幕在这里补落, 之后记录的源就指回视频了.
            dest_library = (
                await repo.get_library(intent.dest_library_id) if intent.dest_library_id is not None else None
            )
            await _carry_over_subtitles(repo, media, intent, source_library, dest_library, safe_dirs, data_dir=data_dir)
        await repo.begin_organize_intent(
            media.id,
            source_path=media.path,
            dest_path=media.path,
            library_root=source_library.path if source_library is not None else intent.library_root,
            dest_library_id=None,
            move_mode=intent.move_mode,
        )
    if enqueue:
        await _ensure_sidecar_organize(repo, media)
    return IntentOutcome.PENDING


async def reconcile_organize_intent(
    repo: Repository,
    intent: OrganizeIntent,
    *,
    safe_dirs: Sequence[Path] | None = None,
    enqueue: bool = True,
    data_dir: Path | None = None,  # (fork)
) -> IntentOutcome:
    """按磁盘实况处置一条整理意图 (启动对账、整理清理遇到有意图的行、挪动返回异常时共用).

    先确认源所在库与去向库的根都能访问, 否则 (NAS 没连上) 原样保留, 不清记录. 然后:

    - 目标的临时文件 (``.<名>.amane-part``) 一律删掉: 它只是没复制完的半成品, 不进账本.
    - 数据库已指向目标: 清记录.
    - 目标在、源不在: 补提交路径.
    - 两边其实是同一个文件 (只差大小写、硬链接): 当作「目标在、源不在」, 只提交, 不删任何东西.
    - 两边都在: 「移动」方式下大小与修改时间一致 (只差最后删源) 就补删源 (直接 unlink) 再提交, 对不上记 error
      并保留; 复制 / 链接方式两边都在是正常状态, 大小一致就提交路径, 对不上同样记 error 保留.
    - 目标不在、源在: 没挪, 清记录. 两边都不在: 记 error, 清记录.
    - (fork, Q626) 库内行已不存在 (删了文件记录 / 媒体库): 源 / 目标写进工作文件, 记录保留, 撤销放回后照常对账.
    - 库内行的路径既不是记录的源也不是目标: 记录已过期 (行被删后 id 复用、文件被另行挪走), 清记录, 不按它改行.
    补提交成功后 (记录在提交前已改为 ``sidecars_pending``) 一律给该行所在库排一个只含这个文件的 ORGANIZE,
    补写 NFO / 链接 / 字幕, 不看 ``enqueue``: 这是这部片第一次补提交, 调用方 (清点步骤) 不会再处理它; 下次对账它已是待补记录,
    不会循环.

    ``sidecars_pending`` 的记录视频没挪动 (库记录的位置就是视频所在) 时交给 ``_reconcile_pending``: 视频不在就清记录,
    在就保留并 (``enqueue`` 为真时) 确保排着补写的整理. ``enqueue`` 只管这一支: 整理任务自己调用时传 ``enqueue=False``,
    它正在处理这个文件, 再排一个只会循环.
    """
    media_id = intent.media_file_id
    media = await repo.get_media_file(media_id)
    source, dest = Path(intent.source_path), Path(intent.dest_path)
    source_library = await repo.get_library(media.library_id) if media is not None else None
    for root in (Path(intent.library_root), *([Path(source_library.path)] if source_library is not None else [])):
        try:
            reachable = await path_is_dir(root)
        except Stalled:  # (fork, Q425)
            reachable = False
        if not reachable:
            logger.warning(
                "organize intent kept, library root not reachable",
                media_file_id=media_id,
                root=str(root),
                source=intent.source_path,
                dest=intent.dest_path,
            )
            return IntentOutcome.KEPT
    await _unlink_quiet(fsops.part_path(dest))

    if media is None:
        logger.warning(
            "organize intent kept, no database row", media_file_id=media_id, source=str(source), dest=str(dest)
        )
        await _note_intent_problem(
            intent,
            safe_dirs,
            None,
            "整理意图对应的库内记录已不存在, 文件位置请人工核对",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )
        return IntentOutcome.KEPT
    if path_key(media.path) not in (path_key(source), path_key(dest)):
        logger.error(
            "organize intent does not match the database row, cleared as stale",
            media_file_id=media_id,
            path=media.path,
            source=str(source),
            dest=str(dest),
        )
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            f"整理意图与库内记录对不上 (记录现指向 {media.path}), 已作废; 文件位置请人工核对",
            source_library=source_library,
            always=True,
            data_dir=data_dir,
        )
        await repo.clear_organize_intent(media_id)
        return IntentOutcome.CLEARED
    pending = intent.phase == INTENT_SIDECARS_PENDING
    if nfc_path(media.path) == nfc_path(str(dest)):
        if pending:
            # 路径早已补提交, 附属文件还没补全 (补排的整理被丢弃 / 中断).
            return await _reconcile_pending(
                repo, intent, media, source_library, safe_dirs=safe_dirs, enqueue=enqueue, data_dir=data_dir
            )
        await repo.clear_organize_intent(media_id)
        return IntentOutcome.CLEARED

    dest_library = await repo.get_library(intent.dest_library_id) if intent.dest_library_id is not None else None
    source_there = await _on_disk(source, source_library, intent)
    dest_there = await _on_disk(dest, dest_library or source_library, intent)
    if (
        source_there is None
        or dest_there is None
        or (
            not source_there
            and not dest_there
            and (
                await _root_empty(source, source_library, intent)
                or await _root_empty(dest, dest_library or source_library, intent)
            )
        )
    ):
        logger.warning(
            "organize intent kept, source or dest unreadable",
            media_file_id=media_id,
            source=str(source),
            dest=str(dest),
        )
        return IntentOutcome.KEPT
    if not dest_there:
        if not source_there:
            logger.error("organize intent: neither source nor dest on disk", media_file_id=media_id, dest=str(dest))
            await _note_intent_problem(
                intent,
                safe_dirs,
                media.number,
                "整理中断后源文件与目标都不在磁盘上",
                source_library=source_library,
                always=pending,
                data_dir=data_dir,
            )
        elif pending:
            # 补排的整理还没挪就停了: 视频仍在库记录的位置, 待补标记保留 (不能当「没挪」清掉).
            return await _reconcile_pending(
                repo, intent, media, source_library, safe_dirs=safe_dirs, enqueue=enqueue, data_dir=data_dir
            )
        await repo.clear_organize_intent(media_id)
        return IntentOutcome.CLEARED
    # 同一个文件 (大小写不敏感的盘上只差大小写、硬链接): 不是两份, 当成「目标在、源不在」, 只提交, 绝不删.
    same_file = await _is_same_file(source, dest) if source_there else True
    if same_file is None:
        logger.error(
            "organize intent: cannot tell whether source and dest are the same file, kept",
            media_file_id=media_id,
            source=str(source),
            dest=str(dest),
        )
        return IntentOutcome.KEPT
    if source_there and not same_file:
        is_move = intent.move_mode == MoveMode.MOVE
        if not await _same_payload(source, dest, check_mtime=is_move):
            logger.error(
                "organize intent: source and dest both exist and differ, kept",
                media_file_id=media_id,
                source=str(source),
                dest=str(dest),
            )
            await _note_intent_problem(
                intent,
                safe_dirs,
                media.number,
                "源与目标都在且内容对不上, 未处理, 请人工核对",
                source_library=source_library,
                data_dir=data_dir,
            )
            return IntentOutcome.KEPT
        if is_move:
            # 与 staged_move 一致直接删源, 不经 fsops.remove: 账本里这次挪动已是一条 MOVE, 再记一条保全会让撤回多留一份.
            try:
                await settle_before_cancel(asyncio.to_thread(source.unlink))
            except OSError as exc:
                failures.item(
                    "organize_intent",
                    media_id,
                    "有 {n} 个文件整理中断后没收好",
                    f"文件 {media_id} 删原文件没删掉, 源和目标各有一份: {exc}",
                    hint=failures.NEXT_START,
                )  # (fork)
                logger.error(
                    "organize intent: removing the copied source failed", media_file_id=media_id, error=str(exc)
                )
                return IntentOutcome.KEPT
            # 删源没经 fsops, 成果清单补记这次挪动 (源 move_out、目标 move_in); 记失败只记日志.
            with output_owner(
                metadata_id=media.metadata_id,
                media_file_id=media.id,
                number=media.number,
                library_id=intent.dest_library_id,
            ):
                await settle_before_cancel(
                    asyncio.to_thread(
                        outputs.record_move,
                        source,
                        dest,
                        library_root=Path(intent.library_root),
                        note="启动对账: 补删源文件",
                    )
                )
    # 先标「附属文件待补」再提交路径: 提交写库期间被取消 (run_uncancellable 让提交做完再抛取消) 或进程被杀时,
    # 记录已是 sidecars_pending, 下次对账走待补分支照样排补写; 反过来顺序则会停在 move,
    # 被当成「库记录已指向目标、已提交」清掉, NFO / 链接 / 图片再也不补.
    # 提交没成时记录仍是待补且库记录在源、视频在目标: 下次对账照样补提交.
    await repo.mark_organize_intent_pending(media_id)
    try:
        found = await commit_organized_media_file(repo, media, dest, Path(intent.library_root), dest_library)
    except Exception as exc:
        failures.item(
            "organize_intent",
            media_id,
            "有 {n} 个文件整理中断后没收好",
            f"文件 {media_id} 库记录没能补提交: {exc}",
            hint=failures.NEXT_START,
        )  # (fork)
        logger.error(
            "organize intent reconcile commit failed, kept", media_file_id=media_id, error=str(exc), exc_info=exc
        )
        return IntentOutcome.KEPT
    if not found:
        await repo.clear_organize_intent(media_id)
        await _note_intent_problem(
            intent,
            safe_dirs,
            media.number,
            "文件已在目标位置, 但库内记录已不存在",
            source_library=source_library,
            data_dir=data_dir,
        )
        return IntentOutcome.CLEARED
    logger.warning(
        "organize interrupted after move, path committed from intent",
        media_file_id=media_id,
        source=intent.source_path,
        dest=intent.dest_path,
    )
    # 只补了路径: NFO / 链接 / 图片还没写. 记录 (提交前已改为 sidecars_pending) 保留, 直到补排的整理成功落盘才清;
    # 去向库根的工作文件同时留一行, 用户在启动询问里丢弃补排的整理也看得到这部片没做完.
    await _note_intent_problem(
        intent,
        safe_dirs,
        media.number,
        "整理被打断: 已补路径, NFO / 链接 / 图片待补",
        source_library=source_library,
        always=True,
        data_dir=data_dir,
    )
    refreshed = await repo.get_media_file(media_id)
    if refreshed is not None:
        await _carry_over_subtitles(repo, refreshed, intent, source_library, dest_library, safe_dirs, data_dir=data_dir)
        await _ensure_sidecar_organize(repo, refreshed)
    return IntentOutcome.COMMITTED


async def reconcile_organize_intents(
    repo: Repository, safe_dirs: Sequence[Path] | None = None, data_dir: Path | None = None
) -> tuple[int, int, int]:
    """启动对账: 逐条处置遗留的整理意图, 返回 (补提交数, 清除数, 保留数)."""
    counts = dict.fromkeys(IntentOutcome, 0)
    for intent in await repo.list_organize_intents():
        try:
            counts[await reconcile_organize_intent(repo, intent, safe_dirs=safe_dirs, data_dir=data_dir)] += 1
        except Exception as exc:
            counts[IntentOutcome.KEPT] += 1
            logger.error(
                "organize intent reconcile crashed, kept",
                media_file_id=intent.media_file_id,
                error=str(exc),
                exc_info=exc,
            )
    return (
        counts[IntentOutcome.COMMITTED],
        counts[IntentOutcome.CLEARED],
        counts[IntentOutcome.KEPT] + counts[IntentOutcome.PENDING],
    )


def _join_notes(*notes: str) -> str:  # (fork)
    return "; ".join(note for note in notes if note)


def _organized_note(
    dest_name: str, legacy_resources: Sequence[str], subtitle_failures: Sequence[SubtitleFailure] = ()
) -> str:
    """工作记录「说明」列: 去向库, 线上没有可用资源时改用了源目录旧资源, (fork) 没搬成的字幕."""
    notes = [f"到 {dest_name}"] if dest_name else []
    if legacy_resources:
        notes.append("线上无可用资源, 用了源目录旧资源: " + "、".join(legacy_resources))
    if subtitle_failures:  # (fork)
        names = "、".join(item.source.name for item in subtitle_failures)
        notes.append(f"部分完成: 字幕没搬成 {len(subtitle_failures)} 个 ({names})")
    return "; ".join(notes)


@dataclass
class FileOperationsResult:
    outcome: PlaceOutcome
    dest: Path | None = None
    """PLACED 是落盘路径; FAILED 时可能仍带路径, 以便回写 MediaFile.path 补链接."""
    conflict_target: Path | None = None
    """CONFLICT 时被占用的目标路径."""
    subtitle_conflicts: list[SubtitleConflict] = field(default_factory=list)
    subtitle_failures: list[SubtitleFailure] = field(default_factory=list)  # (fork) 落盘出错的字幕
    error: str | None = None
    legacy_resources: list[str] = field(default_factory=list)
    """线上没有可用资源、改用源目录旧文件的资源类别 (thumb / poster / fanart / trailer / extrafanart)."""
    nfo_extra_backup: bool = False
    """覆盖前把现有 NFO 另存成了 ``X.nfo.<sha12>.bak`` (已有 ``.bak`` 且内容不同、现有 NFO 又不是 Amane 写的)."""


async def _place_images(
    metadata: Metadata,
    resource_store: ResourceStore,
    web_client: WebClient | None,
    paths: ResolvedPaths,
    config: HotSettings | None,
    copy_resources: Sequence[DownloadableResource] | None,
    *,
    file_info: FileInfo,
    watermark_dir: Path | None,
    library: Library | None,
    trash_batch: TrashBatch | None,
    source_video: Path,
    source_library: Library | None,
    legacy_context: LegacyContext | None,
    actor_genders: Mapping[str, ActorGender] | None,
) -> list[str]:
    """把图片与预告片放到 ``paths``, 返回改用源目录旧资源的类别."""
    logger.debug("downloading images via store", number=metadata.number)
    kinds = set(copy_resources) if copy_resources is not None else set(DownloadableResource)
    # 第一层: 整理时补下载的图包同样要记下载记录, 带上这部片与各网址出自的站 (从库里的各站快照得出)
    with (
        resource_context(
            subject_kind="movie",
            subject_key=metadata.number,
            metadata_id=metadata.id,
            task_id=get_task_id(),
            sites=sites_from_raw(metadata.raw),
        ),
        release_scope(metadata.release),
    ):  # (fork)
        return await _download_images_via_store(
            metadata,
            resource_store,
            web_client,
            paths,
            config,
            kinds,
            file_info=file_info,
            content_type=metadata.content_type,
            watermark_dir=watermark_dir,
            library=library,
            trash_batch=trash_batch,
            source_video=source_video,
            source_library=source_library,
            legacy_context=legacy_context,
            actor_genders=actor_genders,
        )


async def _place_nfo(
    media_file: MediaFile,
    metadata: Metadata,
    paths: ResolvedPaths,
    file_info: FileInfo,
    config: HotSettings | None,
    *,
    library_root: Path | None,
    actor_genders: dict[str, ActorGender] | None,
    nfo_names: Callable[[], Awaitable[NfoView]] | None,
) -> tuple[bool, str | None]:
    """按设置备份旧 NFO 再写; 返回 (是不是另存了一份备份, 没写成的原因)."""
    nfo_options = config.nfo if config is not None else NfoConfig()
    nfo_error: str | None = await nfo_read_only(paths.nfo)  # (fork, Q607) 只读的不改名顶替、不覆盖
    nfo_extra_backup = False
    nfo_backup = NfoBackup(NfoBackupOutcome.NONE)
    if nfo_error is None and nfo_options.backup_existing:
        try:
            nfo_backup = await backup_nfo(paths.nfo, library_root=library_root, is_amane_output=outputs.is_own_file)
        except OSError as exc:  # (fork) 旧 NFO 备份不了就不覆盖
            nfo_error = nfo_backup_failed(paths.nfo, exc)
        nfo_extra_backup = nfo_backup.outcome is NfoBackupOutcome.EXTRA_BACKUP
    # 第三层依据: 这份 NFO 依据的值 / 来源 / 设置 (读不到第二层时为空, 不挡写盘).
    view = await nfo_names() if nfo_names is not None else NfoView(metadata, actor_genders)  # (fork)
    basis = await basis_for(view.metadata, nfo_options, view.actor_genders)
    if nfo_error is None:
        nfo_failures: list[Exception] = []
        with output_owner(basis=basis):
            written = await write_nfo_file(
                view.metadata,
                paths.nfo,
                nfo_options,
                has_subtitle=file_info.has_subtitle,
                definition_label=nfo_definition_label(file_info.definition, is_vr=metadata.vr),
                frame_rate_label=frame_rate_label(media_file.video_frame_rate),
                format3d=effective_format3d(media_file),
                library_root=library_root,
                actor_genders=view.actor_genders,
                original_title=view.original_title,
                on_error=nfo_failures.append,
            )
        if not written:
            nfo_error = await undo_failed_nfo(paths.nfo, nfo_backup, nfo_failures, library_root=library_root)
    return nfo_extra_backup, nfo_error


@dataclass(frozen=True, slots=True)
class CompanionTargets:
    paths: ResolvedPaths
    file_info: FileInfo
    second: bool
    """同一部片的另一份 (版本名那种)."""
    shares_nfo: bool


async def companion_targets(
    repo: Repository,
    media: MediaFile,
    metadata: Metadata,
    library: Library,
    safe_dirs: Sequence[Path] | None,
) -> CompanionTargets:
    """影片现在的位置上附属文件各写到哪."""
    definition = await sync_effective_definition(repo, media, is_vr=metadata.vr)
    file_info = media_file_info(
        media.path, has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=metadata.content_type
    )
    file_info = replace(file_info, definition=definition)
    actor_genders = await repo.get_film_actor_genders(metadata)

    def resolve(video: Path) -> ResolvedPaths:
        return resolve_companion_paths(
            library, metadata, video, file_info=file_info, safe_dirs=safe_dirs, actor_genders=actor_genders
        )

    paths = resolve(Path(media.path))
    planned = await planned_video(repo, media, metadata)
    target = resolve(planned) if planned is not None else paths
    if planned is not None:
        target = replace(target, video=planned)
    second = await second_copy_paths(
        repo,
        media,
        metadata,
        library,
        target,
        file_info=file_info,
        safe_dirs=safe_dirs,
        actor_genders=actor_genders,
    )
    shares = second is not None and paths.nfo == target.nfo
    return CompanionTargets(paths, file_info, second is not None, shares)


@stall.writes  # (fork, Q425)
async def write_companions(
    repo: Repository,
    media_file_id: int,
    config: HotSettings,
    resource_store: ResourceStore,
    *,
    web_client: WebClient | None = None,
    safe_dirs: Sequence[Path] | None = (),
    watermark_dir: Path | None = None,
    mediainfo: bool = False,
    saved: Collection[Path] = (),
) -> str | None:
    """在视频现在的位置写图片、NFO 与 MediaInfo XML (``mediainfo``: 原来有), 不移动、不改名视频. 与整理写的同一套.

    不用写时返回原因; 没写成抛异常.
    """
    media = await repo.get_media_file(media_file_id)
    library = await repo.get_library(media.library_id) if media is not None else None
    if media is None or library is None:
        raise RuntimeError("片库里已经没有这个文件")
    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    if metadata is None:
        return "没有绑定影片资料, 没写刮削内容"
    if normalize_link_template(library.link_template) is not None:
        return "这个库配了链接模板, 没写刮削内容"
    actor_genders = await repo.get_film_actor_genders(metadata)
    # 影片不移动: 只看附属文件的模板
    attached = library.model_copy(update={"video_template": "{number}.{ext}", "link_template": None})
    if missing := missing_template_fields(attached, metadata, actor_genders):
        return f"影片资料缺 {', '.join(missing)}, 没写刮削内容"
    targets = await companion_targets(repo, media, metadata, library, safe_dirs)
    paths, file_info = targets.paths, targets.file_info
    video = Path(media.path)
    write_nfo = library.write_nfo and not targets.shares_nfo
    keep_local = metadata.id is not None and await repo.keeps_local_image(metadata.id)
    # 图片换成现在的; 只有保留本地图的片与第二份影片不动原有的
    keep = keep_local or targets.second
    config = config.model_copy(update={"scraping": config.scraping.model_copy(update={"keep_existing_images": keep})})
    copy_resources = library.copy_resources
    library_root = Path(library.root_for(media.path))
    owner = output_owner(metadata_id=metadata.id, media_file_id=media.id, number=metadata.number, library_id=library.id)
    prefer_token = PREFER_LOCAL_IMAGES.set(keep_local)
    stills_token = _SAVED_STILLS.set((library_root, {path_key(path) for path in saved}))
    try:
        with owner:
            await _place_images(
                metadata,
                resource_store,
                web_client,
                paths,
                config,
                copy_resources,
                file_info=file_info,
                watermark_dir=watermark_dir,
                library=library,
                trash_batch=TrashBatch.start(TrashBatchKind.ORGANIZE),
                source_video=video,
                source_library=library,
                legacy_context=None,
                actor_genders=actor_genders,
            )
            if write_nfo:
                _, error = await _place_nfo(
                    media,
                    metadata,
                    paths,
                    file_info,
                    config,
                    library_root=library_root,
                    actor_genders=actor_genders,
                    nfo_names=lambda: nfo_view(
                        repo,
                        config.name_zh,
                        metadata,
                        actor_genders,
                        config.scraping.download_resources,
                        set(copy_resources),
                        list_sources=config.compilation.list_in_plot,
                    ),
                )
                if error is not None:
                    raise RuntimeError(error)
            if mediainfo:
                await _renew_mediainfo(video, library_root)
    finally:
        _SAVED_STILLS.reset(stills_token)
        PREFER_LOCAL_IMAGES.reset(prefer_token)
    if write_nfo and metadata.id is not None:
        await record_provenance(repo, metadata.id, config, [ProvenanceStage.NFO_WRITE])
    return None


async def _renew_mediainfo(video: Path, library_root: Path) -> None:
    """``<视频名>-mediainfo.xml`` 换成现在这个视频的, 旧的进回收目录."""
    target = video.with_name(f"{video.stem}-mediainfo.xml")
    text = await asyncio.to_thread(mediainfo_xml, video)
    if text is None:
        raise RuntimeError(f"读不出视频信息, 没更新 {target.name}")

    def renew() -> None:
        if target.is_file():
            fsops.remove(target, library_root=library_root)
        fsops.create(target, lambda: fsops.write_text_atomic(target, text), library_root=library_root)

    await asyncio.to_thread(renew)


@owned_by(
    lambda media_file, metadata, *_args, library=None, **_kw: OutputOwner(
        metadata_id=metadata.id,
        media_file_id=media_file.id,
        number=metadata.number,
        library_id=library.id if library is not None else media_file.library_id,
    )
)
@stall.writes  # (fork, Q425)
async def execute_file_operations(
    media_file: MediaFile,
    metadata: Metadata,
    paths: ResolvedPaths,
    move_mode: MoveMode,
    resource_store: ResourceStore,
    file_info: FileInfo,
    download_images: bool = True,
    write_nfo: bool = True,
    copy_resources: Sequence[DownloadableResource] | None = None,
    web_client: WebClient | None = None,
    config: HotSettings | None = None,
    library: Library | None = None,
    safe_dirs: Sequence[Path] | None = (),
    watermark_dir: Path | None = None,
    actor_genders: dict[str, ActorGender] | None = None,
    trash_batch: TrashBatch | None = None,
    before_move: Callable[[Path, Path], Awaitable[None]] | None = None,
    subtitle_extensions: Sequence[str] | None = None,
    source_library: Library | None = None,
    legacy_context: LegacyContext | None = None,
    nfo_names: Callable[[], Awaitable[NfoView]] | None = None,  # (fork) NFO 副本: 图片落盘后才取, 这次下到的算拿到
) -> FileOperationsResult:
    """``file_info`` 由渲染路径的那一次 ``parse_file_info`` 产出, 必须带上 ``has_subtitle``.

    未带库列时函数不报错, 直接少打中字角标 — 调用方负责构造.

    ``trash_batch`` 是本次任务的回收批次: 关闭「保留已有图片」时被替换的旧图挪进其中.
    未传入时按调用时刻生成一个类型为 unknown 的批次.

    ``before_move(source, dest)`` 在真正挪动视频之前调用 (整理用它写「先记后做」的意图记录).
    挪动成功之后的步骤 (链接 / NFO / 字幕 / 缩略图轨) 出任何错都不向外抛, 而是返回带 ``dest`` 的 FAILED:
    视频已经落到新位置, 调用方必须据此把数据库路径提交过去.

    ``subtitle_extensions`` 是在源视频旁发现字幕的扩展名, 应取源文件所在库的设置; None 时取 ``library`` 的设置.

    ``source_library`` 是源文件所在库: 线上拿不到某类资源 (无 URL / 下载失败 / 占位图) 时, 按它的模板与常见命名在
    源目录里找旧资源, 复制 (不是移动) 到新位置. 未传时只按常见命名找.
    """
    source_path = await existing_disk_path(Path(media_file.path))
    if source_path is None:
        logger.warning("source file missing", path=media_file.path)
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error=f"源文件不存在: {media_file.path}")

    # 目标被别的文件占用时立即返回: 不下载图片, 不写附属文件, 不改库内任何路径.
    # 目标是可重建的 .strm 指针时继续, 由 execute_organize 换掉旧内容.
    # 读不出目标状态时同样立即返回, 但记为失败而不是冲突.
    # 目标路径必须与 execute_organize 同一算法: 模板写死扩展名时, 模板渲染结果与真实目标不同.
    dest = video_dest(paths.video.parent, paths.video.stem, source_path)
    check = await target_state(source_path, dest)
    if check.state is TargetState.OCCUPIED and not await is_rebuildable_pointer(source_path, dest):
        logger.warning("organize target occupied", source=str(source_path), dest=str(dest))
        return FileOperationsResult(outcome=PlaceOutcome.CONFLICT, conflict_target=dest)
    if check.state is TargetState.UNKNOWN:
        logger.warning("organize target state unknown", source=str(source_path), dest=str(dest), error=check.error)
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error=check.error)

    # 下载图片; 水印打在库路径副本上, 不能修改 Resource 原图.
    legacy_used: list[str] = []
    if download_images:
        legacy_used = await _place_images(
            metadata,
            resource_store,
            web_client,
            paths,
            config,
            copy_resources,
            file_info=file_info,
            watermark_dir=watermark_dir,
            library=library,
            trash_batch=trash_batch,
            source_video=source_path,
            source_library=source_library,
            legacy_context=legacy_context,
            actor_genders=actor_genders,
        )

    # 发现字幕: 必须在视频移动前检查同目录.
    subtitles: list[Path] = []
    if library is not None:
        subtitles = await discover_subtitles(
            source_path, library.subtitle_extensions if subtitle_extensions is None else subtitle_extensions
        )

    # (fork) 整理时带走 Emby 缩略图轨: 要在视频挪走前按原名找.
    bif_sources = await discover_bif(source_path) if config is not None and config.media_server.carry_bif else []

    library_root = Path(library.path) if library is not None else None
    if before_move is not None:
        await before_move(source_path, dest)
    org_result = await execute_organize(
        source=source_path,
        target_dir=paths.video.parent,
        target_stem=paths.video.stem,
        mode=move_mode,
        library_root=library_root,
    )

    if org_result.outcome is PlaceOutcome.CONFLICT:
        return FileOperationsResult(outcome=PlaceOutcome.CONFLICT, conflict_target=org_result.dest)

    subtitle_conflicts: list[SubtitleConflict] = []
    subtitle_failures: list[SubtitleFailure] = []  # (fork)
    nfo_extra_backup = False
    nfo_error: str | None = None  # (fork) NFO 没写成: 这个文件记失败, 视频 / 字幕照常处理
    try:
        # 写链接; 失败仍带 dest, 以便回写 MediaFile.path.
        if org_result.outcome is PlaceOutcome.PLACED and org_result.dest and paths.link is not None:
            mode = LinkMode(library.link_mode) if library is not None else LinkMode.STRM
            strm_content: str | None = None
            if mode == LinkMode.STRM and library is not None:
                try:
                    strm_content = render_strm_content(
                        library.strm_content_template,
                        org_result.dest,
                        Path(library.path),
                        metadata,
                        source_path=source_path,
                        file_info=file_info,
                        link=paths.link,
                        actor_genders=actor_genders,
                    )
                except ValueError as e:
                    return FileOperationsResult(outcome=PlaceOutcome.FAILED, dest=org_result.dest, error=str(e))
            link_result = await create_video_link(
                org_result.dest,
                paths.link,
                mode,
                content=strm_content,
                library_root=library_root,
                other_roots=[Path(p) for p in library.extra_paths] if library is not None else (),
                strm_template=library.strm_content_template if library is not None else None,
            )
            if link_result.outcome is not PlaceOutcome.PLACED:
                return FileOperationsResult(outcome=PlaceOutcome.FAILED, dest=org_result.dest, error=link_result.error)

        # 写入 NFO.
        if org_result.outcome is PlaceOutcome.PLACED and org_result.dest and write_nfo:
            nfo_extra_backup, nfo_error = await _place_nfo(
                media_file,
                metadata,
                paths,
                file_info,
                config,
                library_root=library_root,
                actor_genders=actor_genders,
                nfo_names=nfo_names,
            )

        # 字幕按模板落到 video_dest 侧.
        if org_result.outcome is PlaceOutcome.PLACED and org_result.dest and library is not None and subtitles:
            subtitle_conflicts = await place_subtitles(
                subtitles,
                video_source=source_path,
                video_dest=org_result.dest,
                library=library,
                metadata=metadata,
                file_info=file_info,
                mode=move_mode,
                safe_dirs=safe_dirs,
                link_dir=paths.link.parent if paths.link is not None else None,
                link_name=paths.link.stem if paths.link is not None else None,
                actor_genders=actor_genders,
                failed=subtitle_failures,
            )
            _report_subtitles(metadata.number, subtitles, subtitle_conflicts, subtitle_failures)  # (fork)

        # (fork) 整理时带走 Emby 缩略图轨: 跟着视频的新名走; 没带走的留在源目录, 由 Emby 重新生成.
        if org_result.outcome is PlaceOutcome.PLACED and org_result.dest and bif_sources:
            await place_bif(bif_sources, source_path, org_result.dest, move_mode, library_root)
    except Exception as exc:
        # 视频已挪走: 不能让异常跳过调用方的路径提交; 失败带 dest 交回, 由调用方提交路径并上报.
        if org_result.outcome is not PlaceOutcome.PLACED or org_result.dest is None:
            raise
        logger.error(
            "organize post-move step failed",
            source=str(source_path),
            dest=str(org_result.dest),
            error=str(exc),
            exc_info=exc,
        )
        return FileOperationsResult(
            outcome=PlaceOutcome.FAILED, dest=org_result.dest, error=f"{type(exc).__name__}: {exc}"
        )

    if org_result.outcome is PlaceOutcome.PLACED and nfo_error is not None:
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, dest=org_result.dest, error=nfo_error)
    if org_result.outcome is PlaceOutcome.PLACED:
        logger.debug("file operations done", number=metadata.number, dest=str(org_result.dest), mode=str(move_mode))
        return FileOperationsResult(
            outcome=PlaceOutcome.PLACED,
            dest=org_result.dest,
            subtitle_conflicts=subtitle_conflicts,
            subtitle_failures=subtitle_failures,
            legacy_resources=legacy_used,
            nfo_extra_backup=nfo_extra_backup,
        )
    logger.debug("file operations failed", number=metadata.number, error=org_result.error)
    return FileOperationsResult(outcome=PlaceOutcome.FAILED, error=org_result.error)


async def _paths_avoiding_sibling(
    repo: Repository,
    media_file: MediaFile,
    metadata: Metadata,
    library: Library,
    paths: ResolvedPaths,
    ext: str,
    file_info: FileInfo,
    safe_dirs: Sequence[Path] | None,
    actor_genders: dict[str, ActorGender],
) -> ResolvedPaths:
    """目标被同号兄弟条目的文件占用时, 把目标路径里番号那一段目录替换为「番号 (variant)」重算一次.

    只在这一种撞名时改: 占用者是别的文件, 或重算后仍被占用, 都原样返回, 由整理照旧记 CONFLICT.
    后缀见 ``folder_label``: variant 是年份就用它, 否则取发行年份, 两者都没有或年份已被同号别的条目占用时取 variant 序号;
    都没有就无从区分. 文件名与 NFO 里的番号不变.
    """
    siblings = await repo.list_metadata_by_number(metadata.number)
    label = folder_label(metadata, siblings) if len(siblings) > 1 else None
    if label is None:
        return paths
    source = await existing_disk_path(Path(media_file.path))
    if source is None:
        return paths
    dest = video_dest(paths.video.parent, paths.video.stem, source)
    check = await target_state(source, dest)
    if check.state is not TargetState.OCCUPIED or await is_rebuildable_pointer(source, dest):
        return paths
    occupant = await repo.get_media_file_by_path(str(dest))
    if occupant is None or occupant.metadata_id is None or occupant.metadata_id == metadata.id:
        return paths
    holder = await repo.get_metadata(occupant.metadata_id)
    if holder is None or holder.number.casefold() != metadata.number.casefold():
        return paths
    retried = resolve_paths(
        library,
        metadata,
        ext=ext,
        file_info=file_info,
        source_path=Path(media_file.path),
        safe_dirs=safe_dirs,
        actor_genders=actor_genders,
        number_dir=f"{metadata.number} ({label})",
    )
    again = await target_state(source, video_dest(retried.video.parent, retried.video.stem, source))
    if again.state is TargetState.OCCUPIED or again.state is TargetState.UNKNOWN:
        return paths
    logger.info("organize target moved aside for sibling entry", number=metadata.number, dest=str(retried.video))
    return retried


@stall.writes  # (fork, Q425)
async def apply_file_operations(
    repo: Repository,
    media_file_id: int | None,
    metadata: Metadata,
    config: HotSettings,
    resource_store: ResourceStore,
    *,
    write_nfo: bool = True,
    copy_resources: Sequence[DownloadableResource] | None = None,
    web_client: WebClient | None = None,
    safe_dirs: Sequence[Path] | None = (),
    watermark_dir: Path | None = None,
    trash_batch: TrashBatch | None = None,
    dest_library: Library | None = None,
    on_move_start: Callable[[], None] | None = None,
    legacy_context: LegacyContext | None = None,
) -> FileOperationsResult | None:
    """缺少 media_file_id 或对应记录时返回 None (跳过, 不视为失败).

    Library 由 MediaFile.library_id 派生. 整理到别的库时传 ``dest_library``: 路径模板、库根、
    NFO 设置取去向库; ``move_mode`` 与字幕扩展名仍取本库 (挪动的是本库的文件, 字幕在它旁边).

    挪动视频前先写一条 ``OrganizeIntent``: 之后即便进程在「文件已挪、路径未提交」时被打断, 启动对账
    (``reconcile_organize_intents``) 也能补上. 记录由调用方在路径提交后清除 (``on_move_start`` 在写完记录后调用).
    """
    if media_file_id is None:
        return None
    media_file = await repo.get_media_file(media_file_id)
    if media_file is None:
        return None
    library = await repo.get_library(media_file.library_id)
    if library is None:
        return None
    target_library = dest_library if dest_library is not None else library

    # 渲染路径后执行落盘.
    ext = Path(media_file.path).suffix.lstrip(".")
    # 分辨率取有效值 (实测优先, 回退文件名标记), {def?}、分辨率水印与 NFO 同口径.
    definition = await sync_effective_definition(repo, media_file, is_vr=metadata.vr)
    file_info = media_file_info(
        media_file.path,
        has_subtitle=media_file.has_subtitle,
        mosaic=media_file.mosaic,
        content_type=metadata.content_type,
    )
    file_info = replace(file_info, definition=definition)
    file_info = await _with_folder_version(media_file, metadata.content_type, library.trailer_pattern, file_info)
    actor_genders = await repo.get_film_actor_genders(metadata)
    paths = resolve_paths(
        target_library,
        metadata,
        ext=ext,
        file_info=file_info,
        source_path=Path(media_file.path),
        safe_dirs=safe_dirs,
        actor_genders=actor_genders,
    )
    paths = await _paths_avoiding_sibling(
        repo, media_file, metadata, target_library, paths, ext, file_info, safe_dirs, actor_genders
    )
    # (fork) 「两个都留」的第二份: 改用 Emby 的多版本写法, 已在的图片不动, 共用的 NFO 不改写.
    if second := await second_copy_paths(
        repo,
        media_file,
        metadata,
        target_library,
        paths,
        file_info=file_info,
        safe_dirs=safe_dirs,
        actor_genders=actor_genders,
    ):
        paths = second.paths
        write_nfo = write_nfo and not second.shares_nfo
        config = config.model_copy(
            update={"scraping": config.scraping.model_copy(update={"keep_existing_images": True})}
        )

    async def _record_intent(source: Path, dest: Path) -> None:
        try:
            await repo.begin_organize_intent(
                media_file_id,
                source_path=str(source),
                dest_path=str(dest),
                library_root=str(target_library.path),
                dest_library_id=dest_library.id if dest_library is not None else None,
                move_mode=str(library.move_mode),
            )
        except Exception as exc:
            raise IntentWriteError(str(exc)) from exc
        if on_move_start is not None:
            on_move_start()

    fop = await execute_file_operations(
        media_file,
        metadata,
        paths,
        library.move_mode,
        resource_store,
        file_info,
        download_images=True,
        write_nfo=write_nfo,
        copy_resources=copy_resources,
        web_client=web_client,
        config=config,
        library=target_library,
        safe_dirs=safe_dirs,
        watermark_dir=watermark_dir,
        actor_genders=actor_genders,
        trash_batch=trash_batch,
        before_move=_record_intent,
        subtitle_extensions=library.subtitle_extensions,
        source_library=library,
        legacy_context=legacy_context,
        nfo_names=(
            (
                lambda: nfo_view(
                    repo,
                    config.name_zh,
                    metadata,
                    actor_genders,
                    config.scraping.download_resources,
                    set(copy_resources) if copy_resources is not None else set(DownloadableResource),
                    list_sources=config.compilation.list_in_plot,
                )
            )
            if write_nfo
            else None
        ),  # (fork) 复制进库路径的种类不写网址, 只下载的写拿到的
    )
    if fop.outcome is PlaceOutcome.PLACED and write_nfo and metadata.id is not None:
        await record_provenance(repo, metadata.id, config, [ProvenanceStage.NFO_WRITE])
    return fop


_VERSION_MOSAIC = {
    DuplicateVersion.NORMAL: None,
    DuplicateVersion.UNCENSORED: Mosaic.UNCENSORED,
    DuplicateVersion.CRACKED: Mosaic.CRACKED,
    DuplicateVersion.LEAKED: Mosaic.LEAKED,
}


async def _with_folder_version(
    media: MediaFile, content_type: ContentType | None, trailer_pattern: str | None, file_info: FileInfo
) -> FileInfo:
    """(fork) 在标过版本的片源文件夹下的文件: 水印与路径模板按定下的版本 (NFO 优先于文件夹), 不按文件名或库里原记的标记."""
    if folder_version(media.path) is None:
        return file_info
    version = await asyncio.to_thread(file_version, media, content_type, trailer_pattern)
    return replace(file_info, mosaic=_VERSION_MOSAIC[version.version])


async def record_nfo_version_as_mosaic(repo: Repository, media: MediaFile, trailer_pattern: str | None) -> None:
    """整理前把片源文件夹下这份文件的版本记进 ``MediaFile.mosaic``: 与整理时用的同一来源 (``file_version``:
    Amane 写的 NFO 优先, 没标的按片源文件夹的设置), 设为普通的清掉原记的标记.

    整理按模板改名、移出片源文件夹, 版本不先记下来, 整理后查重就把它当普通版; 必须在移动之前 (移动后读不到源 NFO).
    记的是原始标记, 不是换算后的值: 有码番号上的「无码」由读的一方套 ``effective_mosaic``, 条目类型改正后能跟着恢复.
    不在片源文件夹下的文件不读盘, 库里记的标记保持原样.
    """
    if media.id is None or (ruled := folder_version(media.path)) is None:
        return
    mosaic = await asyncio.to_thread(nfo_mosaic, Path(media.path), trailer_pattern)
    if mosaic is None and ruled != DuplicateVersion.NORMAL:
        mosaic = Mosaic(ruled)
    if mosaic is media.mosaic:
        return
    await repo.update_media_file(media.id, mosaic=mosaic)
    media.mosaic = mosaic


async def _record_organize_history(
    repo: Repository, media: MediaFile, placed: Path, dest_library: Library | None
) -> None:
    """路径提交成功后留一行持久的「从哪来」记录 (清除源目录旧文件靠它); 写失败只记日志, 不影响整理."""
    if media.id is None:
        return
    try:
        with failures.watch("organize_history", "整理来历写不进, 清理旧文件时会找不到"):
            await repo.add_organize_history(
                media_file_id=media.id,
                metadata_id=media.metadata_id,
                number=media.number,
                source_library_id=media.library_id,
                source_path=media.path,
                dest_path=str(placed),
                dest_library_id=dest_library.id if dest_library is not None else media.library_id,
            )
    except Exception as exc:
        logger.error("organize history write failed", media_file_id=media.id, error=str(exc), exc_info=exc)


async def commit_organized_media_file(
    repo: Repository,
    media: MediaFile,
    placed: Path,
    library_root: Path,
    dest_library: Library | None = None,
) -> bool:
    """整理后的路径仍在 ``library_root`` 内才改 path; 已离开且源路径不在磁盘上则删行.

    整理到别的库时 ``library_root`` 是去向库的根, ``dest_library`` 是去向库, ``library_id``
    与 path 在同一事务里一并改. 不传 ``dest_library`` 时按本库处理, ``library_id`` 不动.

    目标路径已被另一行占用时删本行, 占用行缺少刮削字段则从本行补上. 占用判定经
    ``update_media_file_path`` 与写入同处一个事务: 同一批里的两行落到同一目标时, 后一行
    拿到占用行而不是 UNIQUE 失败, 整理不会整体中断.

    返回 False 表示库内已找不到这一行 (文件在磁盘上已挪走, 记录却没了): 调用方须记错误, 不能当成已整理.
    """
    if media.id is None:
        return True
    library = dest_library if dest_library is not None else await repo.get_library(media.library_id)
    if not is_descendant(placed, library_root):
        source_library = await repo.get_library(media.library_id)
        source_root = source_library.root_for(media.path) if source_library is not None else str(library_root)
        # (fork) 读不到不等于不在: 网络盘此刻断开时保留这一行.
        # 只看 absent、不看 root 是否为空: 整理把最后一部片挪出收件库后, 源库根本来就是空的.
        if (await confirm_missing({media.id: media.path}, source_root)).absent:
            await repo.delete_media_file(media.id, record=False)
        return True

    # 先记后做: 数据库路径只回退这一处, 撤回时把路径 (与所属库) 改回; 其余元数据不退回.
    journal = get_journal()
    seq = None
    new_library_id = dest_library.id if dest_library is not None and dest_library.id != media.library_id else None
    if journal.active and (str(placed) != media.path or new_library_id is not None):
        seq = journal.begin(
            JournalOp.MEDIA_PATH,
            path=media.path,
            dest=str(placed),
            library_root=library_root,
            media_file_id=media.id,
            library_id=media.library_id,
        )
    write = await repo.update_media_file_path(media.id, str(placed), new_library_id)
    if seq is not None:
        journal.done(seq, ok=write.updated is not None)
    if write.updated is not None:
        if library is not None:
            await refresh_external_subtitle(repo, write.updated, library)
        if path_key(media.path) != path_key(placed):
            await _record_organize_history(repo, media, placed, dest_library)
        return True
    occupant = write.occupant
    if occupant is None or occupant.id is None:
        return False
    await inherit_scrape(repo, occupant, media)
    await repo.delete_media_file(media.id, record=False)
    if library is not None:
        await refresh_external_subtitle(repo, occupant, library)
    return True


async def _resolve_local(
    url: str,
    store: ResourceStore,
    client: WebClient,
    *,
    max_bytes: int | None = None,
    kind: ResourceKind | None = None,
    size_policy: SizePolicy | None = None,
) -> Path | None:
    """内部 `/api/resources/{hash}` 与外部 URL 均由 store 解析 (命中缓存直出).

    ``kind`` / ``size_policy`` 与刮削用同一套判据 (疑似占位图不采用, 见 ``ResourceStore.acquire``): 刮削没采用的疑似图,
    整理落盘时同样不能被取来放上 NAS."""
    path = await store.acquire(url, client, max_bytes=max_bytes, kind=kind, size_policy=size_policy)
    # 整理落盘与写入库内的海报 / 封面: 有有效的超分成品就用成品, 否则是原图.
    return await store.preferred(url, path) if path is not None else None


async def _acquire_first_hit(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    max_bytes: int | None = None,
    kind: ResourceKind | None = None,
    size_policy: SizePolicy | None = None,
) -> tuple[str | None, Path | None]:
    """按序取第一个能拿到本地文件的候选, 连同命中的 URL 一起返回."""
    for url in urls:
        path = await _resolve_local(url, store, client, max_bytes=max_bytes, kind=kind, size_policy=size_policy)
        if path:
            return url, path
    return None, None


async def acquire_first_local(
    urls: list[str],
    store: ResourceStore,
    client: WebClient,
    *,
    kind: ResourceKind | None = None,
    size_policy: SizePolicy | None = None,
) -> Path | None:
    return (await _acquire_first_hit(urls, store, client, kind=kind, size_policy=size_policy))[1]


def _write_into_library(
    source: Path, target: Path, library_root: Path | None = None, kind: OutputKind | str | None = None
) -> None:
    """按新文件落盘库内产物: 模式位与 ACL 由目标目录决定, 不继承源文件.

    源在 data 目录, 那里通常只授予容器用户访问; 带上源的元数据会把这张 ACL 搬进媒体库,
    媒体服务器因此读不到产物. 先删掉旧产物再新建, 目标已存在时同样按新文件重写, 重跑整理
    即可修好旧产物.

    不写临时文件再改名: 网盘挂载 (rclone 等) 对刚写入、尚未提交的对象不支持改名, 而写入
    本身成功, 改名返回 EIO 会让整个整理任务中断. 目录不可写时删除与写入先后失败, 按失败
    上报.

    测试模式开启时旧产物挪进存放处而不是删除, 新文件作为新建记账 (见 ``library/fsops.py``).
    """
    try:
        fsops.remove(target, library_root=library_root, missing_ok=True, kind=kind)
        fsops.create(target, lambda: fsops.copy_content(source, target), library_root=library_root, kind=kind)
    except OSError as exc:
        logger.error("library write failed", source=str(source), target=str(target), error=str(exc))
        raise


def _cover_croppable(cover: Path, config: HotSettings) -> bool:
    """与刮削期同一口径 (``media/pipeline.py::materialize_images``): 不是封套扫描图的封面不裁切海报."""
    if not config.scraping.verify_cover:
        return True
    kind = assess_cover(cover, poster_ratio=config.scraping.poster_ratio)
    if kind is not CoverKind.NOT_JACKET:
        return True
    logger.warning("cover is not a jacket scan, poster not cropped", cover=str(cover))
    return False


class PlaceResult(StrEnum):
    """``LibraryImagePlacer`` 对一张图的处理结果."""

    WRITTEN = "written"
    """库内目标不存在或与新图不同, 已写入 (旧图已进回收批次)."""
    UNCHANGED = "unchanged"
    """新图与库内目标逐字节相同, 没有写入也没有回收."""
    KEPT = "kept"
    """开启「保留已有图片」且目标已存在, 原样保留."""
    CROP_FAILED = "crop_failed"
    """从封面裁切海报失败, 库内现有海报原样保留."""
    SKIPPED = "skipped"
    """旧资源读不了或已损坏 (截断的 png 等): 没写, 记了警告, 整理照常继续."""
    NOT_CROPPABLE = "not_croppable"
    """按配置与内容类型不允许从封面裁切海报."""


class LibraryImagePlacer:
    """把图片落到库内路径: 库外生成最终产物 (复制 → 水印), 与库内目标逐字节比较, 不同才写入.

    相同则不写入也不回收, 重跑既不堆积回收目录, 也不会在旧图上叠加第二层水印;
    不同才把旧文件挪进回收批次 (挪动失败即抛错, 不覆盖原图), 再写入新文件, 写入失败把旧文件放回原位并继续抛错.
    作为同步上下文管理器使用 (进入时建库外临时目录, 退出时清掉), 调用方负责放进线程里执行.

    ``keep`` 为真时已存在的目标不动 (整理按 ``scraping.keep_existing_images`` 传入, 其它操作传假, 即强制替换).
    没有 ``config`` 或 ``file_info`` 或水印总开关关闭时不打水印.
    """

    def __init__(
        self,
        *,
        config: HotSettings | None,
        file_info: FileInfo | None,
        content_type: ContentType,
        watermark_dir: Path | None,
        library_root: Path | None,
        trash_batch: TrashBatch,
        keep: bool = False,
    ) -> None:
        self._config = config
        self._file_info = file_info
        self._content_type = content_type
        self._watermark_dir = watermark_dir
        self._library_root = library_root
        self._batch = trash_batch
        self._keep = keep
        self._stamps = config is not None and config.watermark.enabled and file_info is not None
        self._tmp = tempfile.TemporaryDirectory(prefix="amane-place-")
        self._tmp_dir = Path(self._tmp.name)
        self._staged_count = 0

    def __enter__(self) -> LibraryImagePlacer:
        return self

    def __exit__(self, *exc: object) -> None:
        self._tmp.cleanup()

    def _staging(self, suffix: str) -> Path:
        self._staged_count += 1
        return self._tmp_dir / f"{self._staged_count}{suffix}"

    def _stamps_target(self, target: WatermarkTarget) -> bool:
        """总开关开着、有文件信息, 且 ``watermark.targets`` 含 ``target``."""
        return self._stamps and self._config is not None and target in self._config.watermark.targets

    def _apply_watermark(self, path: Path) -> None:
        if self._config is None or self._file_info is None or not self._stamps:
            return
        apply_cover_watermarks_from_info(
            path,
            self._file_info,
            self._content_type,
            jpeg_quality=self._config.scraping.jpeg_quality,
            watermark_dir=self._watermark_dir,
            scale=self._config.watermark.scale,
            corners=self._config.watermark.corners,
        )

    def _install(self, final: Path, target: Path, kind: OutputKind | str | None = None) -> PlaceResult:
        trashed: Path | None = None
        if target.exists():
            if filecmp.cmp(final, target, shallow=False):
                return PlaceResult.UNCHANGED
            trashed = move_to_trash(target, self._batch, self._library_root)
        try:
            fsops.mkdir(target.parent, library_root=self._library_root)
            _write_into_library(final, target, self._library_root, kind)
        except OSError as exc:
            # 写入失败: 旧文件放回原位, 异常继续向上抛, 任务按失败上报.
            if trashed is not None and (left := undo_trash(trashed, target, library_root=self._library_root)):
                raise OSError(f"{exc}; {left}") from exc  # (fork)
            raise
        return PlaceResult.WRITTEN

    def _as_jpeg(self, source: Path) -> Path | None:
        """非 JPEG 的图 (旧资源里的 png / webp) 在库外临时目录转成 JPEG, 质量取 ``scraping.jpeg_quality``.

        读不了或已损坏 (截断、解压炸弹保护等) 返回 None, 由调用方跳过这张."""
        try:
            with Image.open(source) as img:
                if img.format == "JPEG":
                    return source
                quality = self._config.scraping.jpeg_quality if self._config is not None else 95
                out = self._staging(".jpg")
                img.convert("RGB").save(out, "JPEG", quality=quality)
                return out
        except Exception as exc:  # 各图片插件对损坏文件抛的异常类型不一 (OSError / ValueError / SyntaxError / DecompressionBombError ...)
            task_issues.warn("转换旧图", source.name, exc)
            logger.warning("legacy image unreadable, skipped", source=str(source), error=str(exc))
            return None

    @staticmethod
    def _legacy_readable(source: Path) -> bool:
        try:
            with source.open("rb") as f:
                f.read(1)
        except OSError as exc:
            task_issues.warn("读旧文件", source.name, exc)
            logger.warning("legacy file unreadable, skipped", source=str(source), error=str(exc))
            return False
        return True

    def place(
        self,
        source: Path,
        target: Path,
        *,
        cover: WatermarkTarget | None = None,
        ensure_jpeg: bool = False,
        legacy: bool = False,
        kind: OutputKind | str | None = None,
    ) -> PlaceResult:
        """``cover`` 给出这张图的角标类别 (thumb / poster), 且该类别在 ``watermark.targets`` 里时,
        在库外副本上打水印; 不在时原样写入干净的源图. ``source`` 本身不会被改动.

        ``legacy`` 为真表示源是源目录里的旧资源: 读不了 (权限、已损坏) 时返回 ``SKIPPED``, 不让一张坏文件拖垮整理.
        ``ensure_jpeg`` 为真且目标是 .jpg / .jpeg 时, 内容不是 JPEG 的源先转成 JPEG 再落盘 (模板名不变)."""
        if self._keep and target.exists():
            return PlaceResult.KEPT
        if legacy and not self._legacy_readable(source):
            return PlaceResult.SKIPPED
        if ensure_jpeg and target.suffix.lower() in (".jpg", ".jpeg"):
            converted = self._as_jpeg(source)
            if converted is None:
                return PlaceResult.SKIPPED
            source = converted
        final = source
        if cover is not None and self._stamps_target(cover):
            final = self._staging(target.suffix)
            shutil.copyfile(source, final)
            self._apply_watermark(final)
        return self._install(final, target, kind)

    def place_cropped_poster(self, thumb_source: Path, target: Path, *, watermark: bool = True) -> PlaceResult:
        """从未打水印的封面源文件裁切海报, 水印只在裁出的海报上打一层 (``watermark`` 为假或海报不在 ``targets`` 里时不打)."""
        if self._keep and target.exists():
            return PlaceResult.KEPT
        config = self._config
        if (
            config is None
            or not config.scraping.crop_poster
            or not allows_poster_crop(self._content_type)
            or not _cover_croppable(thumb_source, config)
        ):
            return PlaceResult.NOT_CROPPABLE
        cropped = self._staging(".jpg")
        if not crop_poster(
            thumb_source,
            cropped,
            poster_ratio=config.scraping.poster_ratio,
            jpeg_quality=config.scraping.jpeg_quality,
        ):
            # 裁切失败是软失败 (与刮削期一致): 库内现有海报原样保留, 只记错误日志, 不使整理失败.
            logger.error("poster crop failed, existing poster kept", poster=str(target))
            return PlaceResult.CROP_FAILED
        if watermark and self._stamps_target(WatermarkTarget.POSTER):
            self._apply_watermark(cropped)
        return self._install(cropped, target, OutputKind.POSTER)


@in_thread
def _place_library_images(
    paths: ResolvedPaths,
    *,
    thumb_local: Path | None,
    poster_local: Path | None,
    trailer_local: Path | None,
    extrafanart_targets: Sequence[tuple[str, Path]],
    kinds: set[DownloadableResource],
    config: HotSettings | None,
    file_info: FileInfo | None,
    content_type: ContentType,
    watermark_dir: Path | None,
    library_root: Path | None = None,
    trash_batch: TrashBatch | None = None,
    thumb_legacy: bool = False,
    poster_legacy: bool = False,
    trailer_target: Path | None = None,
    fanart_from_thumb: bool = False,
    fanart_local: Path | None = None,
    legacy_kinds: set[str] | None = None,
) -> tuple[bool, set[str]]:
    """返回 (预告片已校验, ``legacy_kinds`` 里真正写进新位置的类别).

    复制封面 / 海报 / 预告片 / extrafanart 到库路径. keep 时已有产物不动, 水印也只打在本次写出的图上.
    fanart 没有刮削来源, 内容取 thumb, 随 thumb 一同重写.
    逐张处理 (库外生成 → 逐字节比较 → 不同才回收旧图再写入) 由 LibraryImagePlacer 完成.

    旧资源 (``*_legacy``) 只补新位置缺的, 按原样复制不打水印; 旧封面只在新位置没有海报时才裁海报 (裁出的也不打水印).
    ``fanart_from_thumb``: 新位置已有 thumb、缺 fanart, 用新位置的 thumb 补 fanart.
    """
    keep = config.scraping.keep_existing_images if config is not None else False
    batch = trash_batch if trash_batch is not None else TrashBatch.start(TrashBatchKind.UNKNOWN)
    trailer_verified = False
    wanted = legacy_kinds or set()
    written: set[str] = set()

    def wrote(kind: str, result: PlaceResult) -> None:
        if kind in wanted and result is PlaceResult.WRITTEN:
            written.add(kind)

    with LibraryImagePlacer(
        config=config,
        file_info=file_info,
        content_type=content_type,
        watermark_dir=watermark_dir,
        library_root=library_root,
        trash_batch=batch,
        keep=keep,
    ) as placer:
        if fanart_from_thumb and DownloadableResource.thumb in kinds and not _is_nonempty_file_sync(paths.fanart):
            placer.place(paths.thumb, paths.fanart, kind=OutputKind.FANART)
        if (
            fanart_local is not None
            and DownloadableResource.thumb in kinds
            and not _is_nonempty_file_sync(paths.fanart)
        ):
            wrote("fanart", placer.place(fanart_local, paths.fanart, kind=OutputKind.FANART, **_jpeg(True)))

        if thumb_local is not None and DownloadableResource.thumb in kinds:
            if not (thumb_legacy and paths.thumb.exists()):
                wrote(
                    "thumb",
                    placer.place(
                        thumb_local,
                        paths.thumb,
                        cover=None if thumb_legacy else WatermarkTarget.THUMB,
                        kind=OutputKind.THUMB,
                        **_jpeg(thumb_legacy),
                    ),
                )
            if not (thumb_legacy and paths.fanart.exists()):
                wrote("thumb", placer.place(thumb_local, paths.fanart, kind=OutputKind.FANART, **_jpeg(thumb_legacy)))

        if DownloadableResource.poster in kinds:
            if poster_local is not None:
                wrote(
                    "poster",
                    placer.place(
                        poster_local,
                        paths.poster,
                        cover=None if poster_legacy else WatermarkTarget.POSTER,
                        kind=OutputKind.POSTER,
                        **_jpeg(poster_legacy),
                    ),
                )
            elif thumb_local is not None and not (thumb_legacy and _is_nonempty_file_sync(paths.poster)):
                # 坏的旧封面不会从这里抛出 (crop_poster 内部转成 CROP_FAILED); 媒体库写入失败照常抛出.
                placer.place_cropped_poster(thumb_local, paths.poster, watermark=not thumb_legacy)

        if trailer_local is not None and DownloadableResource.trailer in kinds:
            target = trailer_target or paths.trailer
            if "trailer" in wanted:
                existed = _is_nonempty_file_sync(target)
                trailer_verified = _place_trailer(placer, trailer_local, target, legacy=True)
                if not existed and _is_nonempty_file_sync(target):
                    written.add("trailer")
            else:
                trailer_verified = _place_trailer(placer, trailer_local, target)

        # 已有剧照目录视为一整套, 不往里混入命名规则不同的新图.
        extrafanart_kept = keep and paths.extrafanart_dir.is_dir() and any(paths.extrafanart_dir.iterdir())
        if extrafanart_targets and DownloadableResource.extrafanart in kinds and not extrafanart_kept:
            extra_options: _PlaceOptions = {"legacy": True} if "extrafanart" in wanted else {}
            _drop_saved_stills(paths.extrafanart_dir)
            for name, p in extrafanart_targets:
                wrote(
                    "extrafanart",
                    placer.place(p, paths.extrafanart_dir / name, kind=OutputKind.EXTRAFANART, **extra_options),
                )

    return trailer_verified, written


async def _cached_first_local(urls: list[str], store: ResourceStore) -> Path | None:
    """只查缓存 (不下载): 内部 ``/api/resources/<hash>`` 按 hash 找, 外部 URL 按地址找."""
    for url in urls:
        token = internal_url_hash(url)
        if token is not None:
            found = await store.get_by_url_hash(token)
            if found is not None:
                return found[1]
            continue
        path = await store.resolve(url)
        if path is not None:
            return await store.preferred(url, path)
    return None


class _PlaceOptions(TypedDict, total=False):
    legacy: bool
    ensure_jpeg: bool


def _jpeg(legacy: bool) -> _PlaceOptions:
    """旧资源: 读不了就跳过, 落盘前确保是 JPEG (见 ``LibraryImagePlacer.place``); 线上资源不带这些参数."""
    return {"legacy": True, "ensure_jpeg": True} if legacy else {}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _place_trailer(placer: LibraryImagePlacer, source: Path, target: Path, *, legacy: bool = False) -> bool:
    """放置预告片; 仅当库内文件已确认与缓存一致时返回真, 调用方据此才可清缓存.

    源文件在放置前消失 (并发任务已清掉缓存) 只跳过预告片, 不使整理失败.
    WRITTEN 比大小与 SHA-256; UNCHANGED 时 ``_install`` 已逐字节比较过, 只比大小.
    """
    try:
        result = (
            placer.place(source, target, legacy=True, kind=OutputKind.TRAILER)
            if legacy
            else placer.place(source, target, kind=OutputKind.TRAILER)
        )
    except FileNotFoundError:
        if source.exists():
            raise
        logger.warning("trailer cache file vanished, trailer skipped", source=str(source), target=str(target))
        return False
    if result in (PlaceResult.KEPT, PlaceResult.SKIPPED):
        return False
    try:
        if target.stat().st_size != source.stat().st_size:
            logger.warning(
                "library trailer size differs from cache, cache kept", source=str(source), target=str(target)
            )
            return False
        if result is PlaceResult.WRITTEN and _file_sha256(source) != _file_sha256(target):
            logger.warning(
                "library trailer hash differs from cache, cache kept", source=str(source), target=str(target)
            )
            return False
    except OSError as exc:
        task_issues.warn("核对库内预告片", source.name, exc)
        logger.warning(
            "cannot verify library trailer, cache kept", source=str(source), target=str(target), error=str(exc)
        )
        return False
    return True


def _is_nonempty_file_sync(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


_is_nonempty_file = read_in_thread(_is_nonempty_file_sync)  # (fork, Q425)


@in_thread
def _has_extrafanart_files(paths: ResolvedPaths) -> bool:
    """(fork) 目标剧照目录里已有内容 (原地整理时就是源目录的旧剧照, ``_find_legacy_assets`` 因此不再往里混旧剧照)."""
    try:
        return paths.extrafanart_dir.is_dir() and any(paths.extrafanart_dir.iterdir())
    except OSError:
        return True  # 读不出来就当有, 不往里写


_SAVED_STILLS: ContextVar[tuple[Path, set[str]] | None] = ContextVar("amane_saved_stills", default=None)
"""(fork) 转码替换写新内容时: (库根, 已经存到别处的旧文件). 写新剧照以前把其中的旧剧照移走, 不两套并存."""


def _drop_saved_stills(folder: Path) -> None:
    """(同步)"""
    if (held := _SAVED_STILLS.get()) is None or not folder.is_dir():
        return
    root, saved = held
    for path in list(folder.iterdir()):
        if path.is_file() and path_key(path) in saved:
            fsops.remove(path, library_root=root)


PREFER_LOCAL_IMAGES: ContextVar[bool] = ContextVar("amane_prefer_local_images", default=False)
"""用户在封面待审里选了「保留本地图」的片整理时置真 (整理循环里设, ``_download_images_via_store`` 读): 封面 / fanart 直接用
源目录旧资源里找到的本地图, 不取线上的 (搬到新文件夹时也一样, 单靠「保留已有图片」只保护目标位置上已有的图)."""


def _edition_compare(metadata: Metadata, config: HotSettings | None) -> EditionCompare:
    """(fork) 版次与文件不同的剧照组让不让位的判法 (``still_choice``); 没给设置时用缺省值."""
    scraping = (config or HotSettings()).scraping
    return EditionCompare(
        redrawn=redrawn_edition_keys(metadata.raw),
        distance=scraping.stills_same_picture_distance,
        count=scraping.stills_compare_count,
    )


async def _download_images_via_store(
    metadata: Metadata,
    store: ResourceStore,
    client: WebClient | None,
    paths: ResolvedPaths,
    config: HotSettings | None,
    kinds: set[DownloadableResource],
    file_info: FileInfo | None,
    content_type: ContentType,
    watermark_dir: Path | None = None,
    library: Library | None = None,
    trash_batch: TrashBatch | None = None,
    source_video: Path | None = None,
    source_library: Library | None = None,
    legacy_context: LegacyContext | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
) -> list[str]:
    """优先用 Resource 已有文件; 缺失则现场 acquire. 返回改用源目录旧资源的类别.

    线上没有可用资源 (无 URL / 下载失败 / 占位图, 或没有网络客户端) 的类别, 在 ``source_video`` 所在目录找旧刮削
    留下的同类文件 (见 ``organize/legacy_assets.py``), 复制到新位置; 线上有可用资源时不用旧的.

    剧照文件名在这里渲染: 补零宽度取决于本轮剧照数量, 只有拿到文件列表后才定得下来.
    """

    if PREFER_LOCAL_IMAGES.get() and config is not None and not config.scraping.keep_existing_images:
        # 保留本地图的片: 目标位置上已有的图也不替换 (原地整理时本地图就在目标位置)
        config = config.model_copy(
            update={"scraping": config.scraping.model_copy(update={"keep_existing_images": True})}
        )
    # 与刮削同一套判据: 刮削没采用的疑似占位图, 整理时也不取.
    policy = size_policy_from_config(config.scraping) if config is not None else None

    async def online_local(urls: list[str], kind: ResourceKind) -> Path | None:
        if not urls:
            return None
        # 没有网络客户端时只查缓存 (含内部 /api/resources 资源): 缓存里有就是线上有.
        if not client:
            return await _cached_first_local(urls, store)
        return await acquire_first_local(urls, store, client, kind=kind, size_policy=policy)

    thumb_local = await online_local(metadata.thumb_urls, "cover") if DownloadableResource.thumb in kinds else None
    poster_local = await online_local(metadata.poster_urls, "poster") if DownloadableResource.poster in kinds else None

    trailer_url: str | None = None
    trailer_local = None
    if DownloadableResource.trailer in kinds:
        # 预告片约 75 MB, 写进库并校验后即清缓存. 先只看缓存 (不触发下载): 缓存没有而库里已有预告片,
        # 视为已入库, 不再下载; 都没有才现场下载.
        for url in metadata.trailer_urls:
            trailer_local = await store.resolve(url)
            if trailer_local is not None:
                trailer_url = url
                break
        if (
            trailer_local is None
            and client is not None
            and metadata.trailer_urls
            and not await _is_nonempty_file(paths.trailer)
        ):
            trailer_url, trailer_local = await _acquire_first_hit(
                metadata.trailer_urls, store, client, max_bytes=TRAILER_MAX_BYTES, kind=VIDEO_KIND
            )

    extrafanart: list[Path] = []
    archive_still = config is not None and config.scraping.extrafanart_archive_fallback  # (fork) 下架片剧照存档兜底
    deferred_keys: list[
        str
    ] = []  # (fork) 兜底来源 / 回合新加的站键与存档兜底: 源目录没有旧剧照时才用 (用户原则: 只补空或失效的, 不覆盖已下好的真图)
    if DownloadableResource.extrafanart in kinds:
        extrafanart_by_site = metadata.extrafanart_urls
        if extrafanart_by_site and client is not None:
            priority = list(extrafanart_by_site.keys())
            if source_video is not None:  # (fork) 有源目录: 先只用非兜底站, 兜底站与存档兜底留到确认没有旧剧照之后
                deferred_keys = round_added_keys(extrafanart_by_site, metadata.raw)
                priority = [k for k in priority if k not in deferred_keys]
                priority = with_whole_sets(extrafanart_by_site, priority)  # (fork) 只有一两张时让整套的组参与
            extrafanart = await store.acquire_extrafanart(
                extrafanart_by_site,
                priority,
                client,
                size_policy=policy,
                archive_fallback=archive_still and source_video is None,  # (fork) 下架片剧照存档兜底
                other_edition=other_edition_keys(metadata.raw),  # (fork)
                edition_compare=_edition_compare(metadata, config),
                current=next(iter(extrafanart_by_site.values()), []),  # (fork) 首组是现用的
            )

    # 线上没拿到的类别回退到源目录旧资源 (只补新位置缺的; 线上有就不用旧的, 剧照部分下载成功也算有).
    thumb_legacy = poster_legacy = fanart_from_thumb = False
    legacy_kinds: set[str] = set()
    trailer_target = paths.trailer
    extrafanart_legacy = False
    legacy_stills_present = False  # (fork) 源目录或目标位置上有旧剧照
    present = await look(partial(_present_targets.sync, paths), path=paths.video)  # (fork, Q425)
    thumb_needed = DownloadableResource.thumb in kinds and thumb_local is None and not {"thumb", "fanart"} <= present
    poster_needed = DownloadableResource.poster in kinds and poster_local is None and "poster" not in present
    trailer_needed = (
        DownloadableResource.trailer in kinds and trailer_local is None and not await _is_nonempty_file(paths.trailer)
    )
    extrafanart_needed = DownloadableResource.extrafanart in kinds and not extrafanart
    fanart_only = thumb_needed and "thumb" in present
    if fanart_only:
        # 新位置已有 thumb、缺 fanart: 不用源目录旧 thumb 顶替已有的 thumb, 只补 fanart (见下).
        thumb_needed = False
    fanart_local: Path | None = None
    prefer_local = PREFER_LOCAL_IMAGES.get() and source_video is not None and DownloadableResource.thumb in kinds
    if source_video is not None and (
        prefer_local or thumb_needed or poster_needed or trailer_needed or extrafanart_needed or fanart_only
    ):
        legacy = await _find_legacy_assets(source_video, metadata, source_library, paths, legacy_context, actor_genders)
        if prefer_local and (legacy.thumb or legacy.fanart):
            # 保留本地图: 封面 / fanart 取本地的, 线上的 (新图) 不要; 海报有本地的用本地的, 没有就从这张本地封面裁.
            thumb_local = legacy.thumb or legacy.fanart
            thumb_legacy = True
            legacy_kinds.add("thumb")
            thumb_needed = fanart_only = False
            fanart_from_thumb = False
            if legacy.fanart is not None and legacy.thumb is not None:
                fanart_local = legacy.fanart
                legacy_kinds.add("fanart")
            if DownloadableResource.poster in kinds:
                poster_local, poster_legacy = (legacy.poster, True) if legacy.poster is not None else (None, False)
                poster_needed = False
                if legacy.poster is not None:
                    legacy_kinds.add("poster")
        if thumb_needed:
            # fanart 与 thumb 同源: 没有旧 thumb 时用旧 fanart 顶上.
            thumb_local = legacy.thumb or legacy.fanart
            if thumb_local is not None:
                thumb_legacy = True
                legacy_kinds.add("thumb")
        if fanart_only and legacy.fanart is not None:
            # 有旧 fanart 时优先用它 (新位置的 thumb 可能打过封面角标, fanart 不该带).
            fanart_local = legacy.fanart
            legacy_kinds.add("fanart")
        if poster_needed and legacy.poster is not None:
            poster_local, poster_legacy = legacy.poster, True
            legacy_kinds.add("poster")
        if trailer_needed and legacy.trailer is not None:
            candidate_target = paths.trailer
            if legacy.trailer.suffix.lower() != paths.trailer.suffix.lower():
                candidate_target = paths.trailer.with_suffix(legacy.trailer.suffix)
            # 换了扩展名的目标上已有预告片时同样视为已入库.
            if not await _is_nonempty_file(candidate_target):
                trailer_local, trailer_target = legacy.trailer, candidate_target
                legacy_kinds.add("trailer")
        if extrafanart_needed and legacy.extrafanart:
            extrafanart = legacy.extrafanart
            extrafanart_legacy = True
            legacy_kinds.add("extrafanart")
        legacy_stills_present = bool(legacy.extrafanart)

    # (fork) 兜底来源 / 回合新加的站与存档兜底: 源目录 (含原地整理时目标位置上) 没有旧剧照才用; 有就照旧用旧剧照, 不覆盖已下好的真图.
    if (
        source_video is not None
        and not extrafanart
        and DownloadableResource.extrafanart in kinds
        and client is not None
        and metadata.extrafanart_urls
        and (deferred_keys or archive_still)
        and not legacy_stills_present
        and not await look(partial(_has_extrafanart_files.sync, paths), path=paths.extrafanart_dir)
    ):
        extrafanart = await store.acquire_extrafanart(
            metadata.extrafanart_urls,
            deferred_keys,
            client,
            size_policy=policy,
            archive_fallback=archive_still,
            other_edition=other_edition_keys(metadata.raw),
            edition_compare=_edition_compare(metadata, config),
            current=next(iter(metadata.extrafanart_urls.values()), []),  # (fork)
        )

    if fanart_only and fanart_local is None and not (config is not None and config.watermark.enabled):
        # 没有旧 fanart: 没开水印时 thumb 是干净的, 拿新位置的 thumb 补 fanart; 开了就不补 (fanart 不该带角标).
        # 库里的 thumb 可能是旧版本 (开了水印就给 thumb 打) 写的, 无从判断是否干净, 所以不看 targets.
        fanart_from_thumb = True

    # 名字与源文件成对落地: 文件名模板只能在这里渲染, 宽度取决于本轮张数.
    extrafanart_targets: list[tuple[str, Path]] = []
    if extrafanart:
        template = library.extrafanart_name_template if library is not None else None
        names = render_extrafanart_names(template or EXTRAFANART_NAME_TEMPLATE_DEFAULT, paths.context, len(extrafanart))
        if extrafanart_legacy:
            # 旧剧照保留原扩展名 (png / webp 不改名成 .jpg).
            names = [
                Path(name).with_suffix(src.suffix.lower()).name for name, src in zip(names, extrafanart, strict=True)
            ]
        extrafanart_targets = list(zip(names, extrafanart, strict=True))

    trailer_verified, written = await _place_library_images(
        paths,
        thumb_local=thumb_local,
        poster_local=poster_local,
        trailer_local=trailer_local,
        extrafanart_targets=extrafanart_targets,
        kinds=kinds,
        config=config,
        file_info=file_info,
        content_type=content_type,
        watermark_dir=watermark_dir,
        library_root=Path(library.path) if library is not None else None,
        trash_batch=trash_batch,
        thumb_legacy=thumb_legacy,
        poster_legacy=poster_legacy,
        trailer_target=trailer_target,
        fanart_from_thumb=fanart_from_thumb,
        fanart_local=fanart_local,
        legacy_kinds=legacy_kinds,
    )
    # 只有真写进新位置的才算用了旧资源 (原地整理逐字节相同 / 开了「保留已有图片」时不误报).
    legacy_used = sorted(written)
    if legacy_used:
        logger.info(
            "online resources unavailable, copied legacy files from source directory",
            number=metadata.number,
            kinds=legacy_used,
            source_dir=str(source_video.parent) if source_video is not None else "",
        )
    if trailer_verified and trailer_url is not None:
        # 不再落盘即删: 只记下库内位置, 本机文件留到「落盘满 N 天」或库超过门槛时由 sweep_placed_trailers 只删文件
        # (记录与网址保留, 下架的片之后仍可知道从哪下).
        try:
            await store.mark_placed(trailer_url, trailer_target, test_mode=get_journal().active)
        except Exception as exc:  # 记落盘位置失败只意味着不会被自动清理, 不影响整理结果
            logger.warning("failed to record trailer placement", url=trailer_url, error=str(exc))
    return legacy_used


@in_thread
def _present_targets(paths: ResolvedPaths) -> set[str]:
    """新位置上已经有内容的图片类目标 (旧资源只补缺, 不覆盖已有的)."""
    named = {"thumb": paths.thumb, "poster": paths.poster, "fanart": paths.fanart}
    return {name for name, path in named.items() if _is_nonempty_file_sync(path)}


async def _snapshot_source_titles(
    directories: set[Path], media_extensions: Iterable[str], subtitle_extensions: Iterable[str]
) -> dict[str, frozenset[str]]:
    # (fork, Q425) 逐个目录放下不等: 目录多时整批查的总时长不定
    snapshot: dict[str, frozenset[str]] = {}
    for directory in directories:
        read = partial(snapshot_titles, (directory,), media_extensions, subtitle_extensions)
        snapshot.update(await look(read, path=directory))
    return snapshot


@read_in_thread  # (fork, Q425)
def _find_legacy_assets(
    source_video: Path,
    metadata: Metadata,
    source_library: Library | None,
    paths: ResolvedPaths,
    context: LegacyContext | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
) -> LegacyAssets:
    """旧资源与新位置同一路径 (原地整理) 的候选被跳过; 新位置剧照目录已有内容时不再往里混旧剧照."""
    assets = find_legacy_assets(
        source_video,
        metadata,
        source_library,
        target_thumb=paths.thumb,
        target_poster=paths.poster,
        target_fanart=paths.fanart,
        target_trailer=paths.trailer,
        target_extrafanart_dir=paths.extrafanart_dir,
        video_extensions=context.video_extensions if context is not None else (),
        known_titles=context.known_titles if context is not None else None,
        actor_genders=actor_genders,
    )
    try:
        if assets.extrafanart and paths.extrafanart_dir.is_dir() and any(paths.extrafanart_dir.iterdir()):
            assets.extrafanart = []
    except OSError:
        assets.extrafanart = []
    return assets


@read_in_thread
def _classify_indexed(path: Path, scan: LibraryScan) -> LibraryFileKind | None:
    return scan.classify(path)


class OrganizeHandler(TaskHandler[OrganizePayload, OrganizeResult]):
    """依据已有 Metadata 整理范围内的 MediaFile; 不刮削, 不修改 Metadata, 不扫描磁盘.

    同库执行期与 DELETE 共用一把锁.
    """

    def __init__(
        self,
        repo: Repository,
        config: HotSettings,
        resource_store: ResourceStore,
        web_client: WebClient | None = None,
        safe_dirs: Sequence[Path] | None = (),
        watermark_dir: Path | None = None,
        *,
        library_locks: LibraryTaskLocks | None = None,
        hot_source: HotSource | None = None,
        data_dir: Path | None = None,
    ):
        super().__init__(payload_t=OrganizePayload, result_t=OrganizeResult)
        self._data_dir = data_dir
        """旧 NFO 留底目录的上级 (数据目录); 自动清除旧文件时用, 缺省则旧 NFO 不清除."""
        self._hot_source = hot_source
        """注入后, 每个文件开始前经它重取热配置与网络栈; 没注入时用下面构造时的那份."""
        self._repo = repo
        self._config = config
        self._web_client = web_client
        self._resource_store = resource_store
        self._safe_dirs = safe_dirs
        self._watermark_dir = watermark_dir
        self._library_locks = library_locks if library_locks is not None else LibraryTaskLocks()

    def _hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._config

    def _current_web_client(self) -> WebClient | None:
        return self._hot_source.web_client() if self._hot_source is not None else self._web_client

    async def _load_scope(self, payload: OrganizePayload, library: Library) -> list[MediaFile]:
        assert library.id is not None
        if payload.media_file_ids is not None:
            return await self._repo.list_media_files(library_id=library.id, ids=payload.media_file_ids, limit=None)
        indexed = await self._repo.list_media_files(library_id=library.id, limit=None)
        if nfc_path(payload.path) != nfc_path(library.path):
            return [mf for mf in indexed if path_is_under(mf.path, payload.path)]
        return indexed

    async def _load_target(self, target_id: int | None) -> Library | str | None:
        """整理去向库; 未设置返回 None, 不可用时返回失败原因."""
        if target_id is None:
            return None
        target = await self._repo.get_library(target_id)
        if target is None:
            return f"整理去向的媒体库 {target_id} 不存在"
        if not await path_is_dir(Path(target.path)):
            return f"整理去向的媒体库「{target.name}」的目录不存在: {target.path}"
        return target

    async def handle(self, payload: OrganizePayload) -> TaskResult[OrganizeResult]:
        await wait_detached_organize()  # 上一次被取消后还在收尾的文件先做完, 免得与这次同写一个目标
        library = await self._repo.get_library(payload.library_id)
        if library is None:
            return TaskResult(
                success=False, error=f"媒体库 {payload.library_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
            )
        assert library.id is not None
        library_root = Path(library.path)
        # (fork, Q425) 任何磁盘查询之前: 卡住时推迟, 不是失败
        related = [i for i in (library.id, library.organize_target_id, library.misfit_target_id) if i is not None]
        if waiting := await stalled_postpone(self._repo, related):
            return waiting
        if not await path_is_dir(library_root):
            return TaskResult(success=False, error=f"不是目录: {library.path}")
        if payload.media_file_ids is None:
            scope = Path(payload.path) if payload.path else library_root
            if nfc_path(str(scope)) != nfc_path(library.path) and not await path_is_dir(scope):
                return TaskResult(success=False, error=f"不是目录: {scope}")

        organize_target = await self._load_target(library.organize_target_id)
        misfit_target = await self._load_target(library.misfit_target_id)
        for target in (organize_target, misfit_target):
            if isinstance(target, str):
                return TaskResult(success=False, error=target)
        assert not isinstance(organize_target, str) and not isinstance(misfit_target, str)

        apart = await apart_libraries(self._repo, self._hot().compilation, library, self._safe_dirs)  # (fork) 总集编
        if isinstance(apart, str):
            return TaskResult(success=False, error=apart)

        # 本库与各去向库的锁按 id 升序依次取: 去向库自己的整理 / 删除不会与这次并发, 也不会死锁.
        targets = (organize_target, misfit_target, *apart.others)
        lock_ids = sorted({library.id, *(t.id for t in targets if t and t.id is not None)})
        if waiting := await stalled_postpone(self._repo, lock_ids):  # (fork, Q425)
            return waiting
        async with AsyncExitStack() as stack:
            for lock_id in lock_ids:
                await stack.enter_async_context(await self._library_locks.get(lock_id))
            result = await self._handle_unlocked(payload, library, organize_target, misfit_target, apart)
        # 整理结束后安排一次到期预告片本机缓存的清理: 后台跑、进程内节流, 不拖整理任务也不改它的状态
        # (测试模式开着或账本里还有可撤回记录时清理整个跳过, 见 sweep_test_mode_state).
        schedule_trailer_sweep(self._resource_store, self._repo, self._hot)
        return result

    async def _drop_indexed(self, mf: MediaFile, removed: list[RemovedMediaFiles], settled_ids: set[int]) -> None:
        """整理前清掉一行已不在库里的文件. 带路径 / 无意图条件的删除: 整理意图未收尾的行先按磁盘实况就地对账, 不能直接删."""
        assert mf.id is not None
        if gone := await self._repo.delete_missing_media_file(mf.id, mf.path):
            removed.append(gone)
        elif (intent := await self._repo.get_organize_intent(mf.id)) is not None:
            # 本任务就在处理这个文件: 待补记录不再另排整理 (否则排出的整理又走到这里, 循环).
            outcome = await reconcile_organize_intent(
                self._repo, intent, safe_dirs=self._safe_dirs, enqueue=False, data_dir=self._data_dir
            )
            if outcome is IntentOutcome.COMMITTED:
                settled_ids.add(mf.id)
            elif outcome is IntentOutcome.CLEARED and (
                gone := await self._repo.delete_missing_media_file(mf.id, mf.path)
            ):
                # 记录已清 (视频确实不在了): 行按缺失删掉, 不留给下一次.
                removed.append(gone)

    async def _handle_unlocked(
        self,
        payload: OrganizePayload,
        library: Library,
        organize_target: Library | None,
        misfit_target: Library | None,
        apart: ApartLibraries,
    ) -> TaskResult[OrganizeResult]:
        indexed = await self._load_scope(payload, library)
        # 开始时就「附属文件待补」的文件: 本任务没能把它整理成功 (被跳过 / 失败) 时, 结束前清掉标记并写工作文件,
        # 免得标记一直挂着, 每次启动对账再排一个同样会失败的整理.
        scope_ids = {mf.id for mf in indexed if mf.id is not None}
        pending_ids = {
            i.media_file_id
            for i in await self._repo.list_organize_intents()
            if i.phase == INTENT_SIDECARS_PENDING and i.media_file_id in scope_ids
        }
        # 不收尾的文件: 本任务里挪成 / 补提交过路径的 (标记由整理成功或补排的整理收尾), 以及只是暂缓的
        # (片长重判出错、自动整理跳过已整理过的、多段副本没凑齐): 之后还会被整理, 标记留着.
        settled_ids: set[int] = set()
        skipped = 0
        if payload.media_file_ids and not indexed:
            # 勾选快照里的行在本次运行前已消失 (自动整理的单文件范围是主要来源): 不是「空跑」, 记一次跳过.
            logger.warning("organize scope missing", library_id=library.id, media_file_ids=payload.media_file_ids)
            skipped += 1
        library_root = Path(library.path)
        start_hot = self._hot()
        media_extensions = frozenset(start_hot.watcher.media_extensions) or MEDIA_EXTENSIONS
        scan = LibraryScan(
            trailer_pattern=library.trailer_pattern,
            blacklist_patterns=library.blacklist_patterns,
            min_file_size=library.min_file_size,
            media_extensions=media_extensions,
        )
        # 工作文件只在会整理到别的库时写, 位置是整理去向库根, 没设则本库根.
        worklog: OrganizeWorklog | None = None
        if library.organize_target_id is not None or library.misfit_target_id is not None or apart.others:
            worklog = OrganizeWorklog(
                Path((organize_target or library).path),
                self._safe_dirs,
                library.name,
                library.path,
                self._data_dir,  # (fork) 写不进去的行先排队
            )
        live: list[MediaFile] = []
        removed: list[RemovedMediaFiles] = []  # 删掉的行: 删完重判片长 (副本少了一份)
        vanished: list[MediaFile] = []  # (fork) 看不到的行: 逐个看完再一起判断是真的不在还是读不到
        prune_total = len(indexed)
        if prune_total:
            await self.report_progress(0, prune_total, "prune")
            for i, mf in enumerate(indexed, start=1):
                if mf.id is not None:
                    mf_path = Path(mf.path)
                    if not library.contains(mf_path) or is_in_reserved_dir(mf_path):
                        await self._drop_indexed(mf, removed, settled_ids)
                    elif await existing_disk_path(mf_path, follow_symlinks=False) is None:
                        vanished.append(mf)
                    else:
                        kind = await _classify_indexed(mf_path, scan)
                        if kind is LibraryFileKind.UNWANTED or kind is LibraryFileKind.SKIP:
                            skipped += 1
                            if worklog is not None:
                                await worklog.record(WorkResult.RULE_SKIPPED, number=mf.number, source=mf.path)
                        else:
                            # MEDIA, 以及 classify 返回 None 的已索引行 (不在当前扩展名白名单,
                            # 例如库曾用 patterns 收过 .txt). 仍按索引落盘, 不按扫描 glob 再裁一次.
                            live.append(mf)
                await self.report_progress(i, prune_total, "prune")
            unreachable = False
            if vanished:
                verdict = await judge_missing(
                    library,
                    vanished,
                    total=await self._repo.count_media_files(library_id=library.id),
                    basis=RemovalBasis.SIGHT,
                )
                for mf in verdict.removable:
                    await self._drop_indexed(mf, removed, settled_ids)
                if left := [*verdict.present, *verdict.held]:
                    skipped += len(left)
                    settled_ids.update(mf.id for mf in left if mf.id is not None)
                    logger.warning(
                        "missing files kept in db",
                        library_id=library.id,
                        held=len(verdict.held),
                        reappeared=len(verdict.present),
                        reasons=verdict.reasons,
                    )
                # 个别路径读不到只跳过那几行, 库文件夹读不到才中止.
                unreachable = HoldReason.UNREACHABLE in verdict.held_by
            if not await recheck_after_removal(self._repo, self._hot().video_info, removed):
                # 重判出错: 剩下的分段可能刚失去挂在被删文件上的片长审核, 这次不放行它们. 之后的整理不会再为此重判
                # (要等启动、库扫描或改容差时的核对), 所以记 warning 带文件 id.
                affected = {i for gone in removed for i in gone.metadata_ids}
                held_back = [mf for mf in live if mf.metadata_id in affected]
                settled_ids.update(mf.id for mf in held_back if mf.id is not None)
                if held_back:
                    logger.warning(
                        "organize skipped files after failed duration recheck",
                        media_file_ids=[mf.id for mf in held_back],
                    )
                    skipped += len(held_back)
                    live = [mf for mf in live if mf.metadata_id not in affected]
            if unreachable:
                return TaskResult(success=False, error=f"媒体库文件夹读不到, 整理已中止: {library.path}")
        else:
            live = indexed

        already_organized = 0
        if payload.skip_organized and live:
            # 自动整理后继: 同一文件的重复整理 (排队期间被重复派生) 只做一次; 判定依据见 ``organized_media_file_ids``.
            done_ids = await self._repo.organized_media_file_ids(live)
            settled_ids.update(done_ids)
            if done_ids:
                already_organized = sum(1 for mf in live if mf.id in done_ids)
                live = [mf for mf in live if mf.id not in done_ids]
        organized = 0
        misfit = 0
        conflicted = 0
        conflicts: list[OrganizeConflict] = []
        failed = 0
        total = len(live)
        # 旧资源回退要判断目录里是不是只有一部片: 先于任何视频被挪走, 按源目录记一份片数快照 (之后目录会被腾空).
        legacy_ctx = LegacyContext(
            frozenset(media_extensions),
            await _snapshot_source_titles(
                {Path(mf.path).parent for mf in live}, media_extensions, library.subtitle_extensions
            ),
        )
        # 本次任务共用一个回收批次: 关闭保留已有图片时, 被替换的旧图都归入同一个批次目录.
        trash_batch = TrashBatch.start(TrashBatchKind.ORGANIZE)
        # 「整理成功后自动清除」(默认关闭) 挪走的旧文件另成一个批次, 到回收目录里还原.
        legacy_batch = TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP)
        legacy_cleaned = 0
        legacy_problems = 0
        nfo_extra_backups = 0
        # 只有移动方式会移走源文件, 复制 / 硬链接 / 符号链接不腾空目录.
        prune_candidates: set[Path] = set()
        collect_prune = payload.prune_empty_dirs and library.move_mode is MoveMode.MOVE
        cancel_after_finish = False
        try:
            if total == 0:
                await self.report_progress(1, 1, "done")
            else:
                await self.report_progress(0, total, "organize")
                baseline = start_hot
                for i, media_file in enumerate(live, start=1):
                    path_str = media_file.path
                    file_path = Path(path_str)
                    # 每个文件开始前重取热配置 (NFO、水印、资源复制、查重开关); 库设置在执行时已从库里读.
                    file_hot = self._hot()
                    web_client = self._current_web_client()
                    if log_hot_change("organize_file", baseline, file_hot, _ORGANIZE_SCOPES, path=path_str):
                        baseline = file_hot
                    metadata = (
                        await self._repo.get_metadata(media_file.metadata_id)
                        if media_file.metadata_id is not None
                        else None
                    )
                    if metadata is None:
                        skipped += 1
                        if worklog is not None:
                            await worklog.record(WorkResult.UNSCRAPED, number=media_file.number, source=path_str)
                        await self.report_progress(i, total, file_path.name)
                        continue

                    if (held := await identity_gate(self._repo, media_file)) is not None:
                        # 旧 NFO 与网上差别很大, 视频是不是这部片没能确认: 不移动、不写 NFO、不动图片; 待人工确认.
                        # 放在这里而不是不生成整理后继, 已在队列里的整理任务也被拦下.
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str, target="", reason=OrganizeConflictReason.identity_unconfirmed
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.IDENTITY,
                                number=metadata.number,
                                source=path_str,
                                note=f"视频是否为这部片待确认 ({enum_text(held.verdict) if held.verdict else '-'})"
                                + (f": {held.reason}" if held.reason else ""),
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    if held_items := await unresolved_gate(self._repo, media_file.metadata_id, enabled_kinds(file_hot)):
                        # 影片 / 演员 / 片商 / 封面等还有待审项: 不移动、不写 NFO、不动图片, 留在原处待人工处理 (落盘前确认).
                        # 同 identity_gate 放在整理内部, 已在队列里的整理任务也被拦下; 处理完后下次整理自动放行.
                        summary = describe_unresolved(held_items)
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str,
                                    target="",
                                    reason=OrganizeConflictReason.unresolved_reviews,
                                    detail=summary,
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.UNRESOLVED,
                                number=metadata.number,
                                source=path_str,
                                note=f"落盘前确认: 还有待审项 ({summary}), 处理后再整理",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    keep_local_cover = False
                    if metadata.id is not None and await self._repo.keeps_local_image(metadata.id):
                        # 用户在封面待审里选了「保留本地图」: 这部片按「保留已有图片」处理, 整理不替换本地图.
                        keep_local_cover = True
                        file_hot = file_hot.model_copy(
                            update={"scraping": file_hot.scraping.model_copy(update={"keep_existing_images": True})}
                        )

                    if (
                        payload.skip_organized
                        and media_file.id is not None
                        and await self._repo.duration_segments_pending(media_file.id)
                    ):
                        settled_ids.add(media_file.id)
                        # 多段副本还没凑齐 (同目录有同组分段还没挂上影片): 自动整理暂缓, 不建审核. 先整理走的分段会与后刮完的
                        # 分到两个目录, 各自被判成「片长不符」. 最后一段刮完、核对通过后由刮削补排整组 (release_completed_copy);
                        # 手动整理 (skip_organized 为假) 不受此限, 是剩下的分段刮不成时的出口.
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str, target="", reason=OrganizeConflictReason.segments_pending
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.SEGMENTS_PENDING,
                                number=metadata.number,
                                source=path_str,
                                note="同一份副本还有分段没刮削, 刮完后自动补排; 也可手动整理",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    version = await asyncio.to_thread(
                        file_version, media_file, metadata.content_type, library.trailer_pattern
                    )
                    if version.conflict is not None:
                        # 片源文件夹定的版本与文件名写的不一致: 不移动、不写 NFO, 等人工改文件名或文件夹设置.
                        detail = (
                            f"片源文件夹定的是{enum_text(version.version)}, 文件名写的是{enum_text(version.conflict)}"
                        )
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str,
                                    target="",
                                    reason=OrganizeConflictReason.version_mismatch,
                                    detail=detail,
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.VERSION_MISMATCH,
                                number=metadata.number,
                                source=path_str,
                                note=f"{detail}; 改文件名或文件夹设置后再整理",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    try:
                        existing = (
                            await duplicate_gate(self._repo, media_file, metadata)
                            if file_hot.nfo.duplicate_check
                            else None
                        )
                    except DuplicateAlreadyResolved:
                        # (fork) 查重期间用户在审核页处理了 (或文件记录已删): 不整理, 也不记成重复冲突
                        skipped += 1
                        note = "重复审核已由用户处理 (或文件记录已删除), 本次不整理, 下次按最新状态重算"
                        current_recorder().info(
                            "duplicate review handled during the check, not organized; recomputed next time",
                            media_file_id=media_file.id,
                            number=metadata.number,
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.REVIEW_HANDLED, number=metadata.number, source=path_str, note=note
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue
                    if existing:
                        # 库里已有同番号同版本的文件: 不移动、不写 NFO、不动图片; 待人工在冲突审核里处理.
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str, target=existing.path, reason=OrganizeConflictReason.duplicate
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.DUPLICATE,
                                number=metadata.number,
                                source=path_str,
                                note=f"已有: {existing.path}",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    # 放错库的影片去纠错库, 不再套本库的系列文件夹校验 (它按本库的布局判断).
                    # (fork, 12-21 系列门槛) 系列没激活 (本库只有 1 部) 按单集片算; 激活后已在单集库的那部下次整理判成放错库.
                    series_active = await self._repo.series_active(metadata.series)
                    # (fork) 待弃置、总集编先看: 有单独的文件夹就去那里, 不再判断放没放错库.
                    apart_library = await apart.library_for(
                        self._repo, metadata, series_active=series_active, media_file_id=media_file.id
                    )
                    to_apart = apart_library is not None and apart_library.id != library.id
                    is_misplaced = (
                        misfit_target is not None
                        and apart_library is None
                        and is_misfit(library.series_kind, metadata.series, active=series_active)
                    )
                    dest_library = apart_library if to_apart else misfit_target if is_misplaced else organize_target
                    # (fork) 标记已撤、从待弃置移回的记成「纠错移出」.
                    returning = apart_library is not None and to_apart and apart_library.id in apart.back_ids
                    as_misfit = is_misplaced or returning
                    aside_note = ""
                    if apart_library is not None and to_apart and apart.discards(apart_library):
                        assert metadata.id is not None
                        if found := await self._repo.discard_candidates([metadata.id]):
                            aside_note = describe_overlap(found[metadata.id][0])
                    elif apart.in_discard and apart_library is None:
                        aside_note = "标记已撤, 找不到原来的媒体库, 留在待弃置文件夹"

                    if (
                        not is_misplaced
                        and not to_apart
                        and file_hot.nfo.series_folder_check
                        and not await series_folder_gate(self._repo, media_file, metadata, library_root)
                    ):
                        # 不移动、不写 NFO、不动图片; 待人工在冲突审核里处理.
                        conflicted += _record_conflicts(
                            conflicts,
                            [
                                OrganizeConflict(
                                    path=path_str,
                                    target=metadata.series or "",
                                    reason=OrganizeConflictReason.series_mismatch,
                                )
                            ],
                        )
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.SERIES_FOLDER,
                                number=metadata.number,
                                source=path_str,
                                note=f"系列: {metadata.series or ''}",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    # 路径模板、库根、NFO 与资源复制取去向库; payload 显式给出的值优先.
                    target_library = dest_library if dest_library is not None else library
                    if not is_series_entry(metadata.series, active=series_active) and (
                        series_error := single_library_series_template_error(target_library)
                    ):
                        # 已存在的违规库: 不落盘, 免得写出 Unknown 系列目录.
                        logger.warning("organize failed", path=path_str, error=series_error)
                        failed += 1
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.FAILED,
                                number=metadata.number,
                                source=path_str,
                                note=f"{target_library.name}: {series_error}",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue
                    # (fork) 通用规则: 去向库的任一路径模板引用了影片没有的资料 (系列、片商、演员…) 时不落盘,
                    # 免得在库里写出 Unknown 文件夹. 记失败留在原处, 补资料或改模板后重跑即可.
                    if missing := missing_template_fields(
                        target_library, metadata, await self._repo.get_film_actor_genders(metadata)
                    ):
                        missing_error = missing_template_fields_error(target_library, missing)
                        logger.warning("organize failed", path=path_str, error=missing_error)
                        failed += 1
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.FAILED, number=metadata.number, source=path_str, note=missing_error
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue
                    write_nfo = target_library.write_nfo if payload.write_nfo is None else payload.write_nfo
                    copy_resources = (
                        target_library.copy_resources if payload.copy_resources is None else payload.copy_resources
                    )

                    settled_under_cancel: list[FileOperationsResult | None] = []

                    async def _record_settled(
                        result: FileOperationsResult | None,
                        *,
                        _settled: list[FileOperationsResult | None] = settled_under_cancel,
                        _metadata: Metadata = metadata,
                        _path: str = path_str,
                        _misplaced: bool = as_misfit,
                        _aside: str = aside_note,
                        _dest_name: str = dest_library.name if dest_library is not None else "",
                    ) -> None:
                        """取消到来前已经挪走并提交的文件: 在取消传播之前补记工作文件 (只有挪成的才有记录)."""
                        _settled.append(result)
                        if worklog is None or result is None or result.dest is None:
                            return
                        placed = result.outcome is PlaceOutcome.PLACED
                        await worklog.record(
                            (WorkResult.MISFIT if _misplaced else WorkResult.ORGANIZED)
                            if placed
                            else WorkResult.FAILED,
                            number=_metadata.number,
                            source=_path,
                            dest=result.dest,
                            note=_join_notes(
                                _organized_note(_dest_name, result.legacy_resources, result.subtitle_failures), _aside
                            )
                            if placed
                            else (result.error or ""),
                        )

                    await record_nfo_version_as_mosaic(self._repo, media_file, library.trailer_pattern)
                    prefer_token = PREFER_LOCAL_IMAGES.set(keep_local_cover)
                    try:
                        fop_result = await self._place_and_commit(
                            media_file,
                            metadata,
                            write_nfo=write_nfo,
                            copy_resources=copy_resources,
                            trash_batch=trash_batch,
                            dest_library=dest_library,
                            target_library=target_library,
                            on_cancel_settled=_record_settled,
                            hot=file_hot,
                            web_client=web_client,
                            legacy_context=legacy_ctx,
                        )
                    except asyncio.CancelledError:
                        # 取消落在最后一个文件已挪走并提交之后: 整理其实做完了, 任务按完成记, 不报「已由用户取消」(Q100).
                        # 工作文件已由 _record_settled 记过; 余下的旧文件清除等后续步骤不再做 (用户要的是停下).
                        settled = settled_under_cancel[0] if settled_under_cancel else None
                        current = asyncio.current_task()
                        if (
                            i != total
                            or settled is None
                            or settled.outcome is not PlaceOutcome.PLACED
                            or current is None
                        ):
                            raise
                        current.uncancel()
                        cancel_after_finish = True
                        if as_misfit:
                            misfit += 1
                        else:
                            organized += 1
                        if media_file.id is not None:
                            settled_ids.add(media_file.id)
                        logger.info("organize cancel arrived after the last file settled", path=path_str)
                        break
                    finally:
                        PREFER_LOCAL_IMAGES.reset(prefer_token)
                    if fop_result is None:
                        skipped += 1
                        if worklog is not None:
                            await worklog.record(
                                WorkResult.FAILED,
                                number=metadata.number,
                                source=path_str,
                                note="媒体文件或媒体库记录已不存在",
                            )
                        await self.report_progress(i, total, file_path.name)
                        continue

                    if fop_result.dest is not None and media_file.id is not None:
                        settled_ids.add(media_file.id)
                    match fop_result.outcome:
                        case PlaceOutcome.PLACED:
                            if as_misfit:
                                misfit += 1
                            else:
                                organized += 1
                            nfo_extra_backups += int(fop_result.nfo_extra_backup)
                            cleanup_note = ""
                            organized_note = _join_notes(
                                _organized_note(
                                    dest_library.name if dest_library is not None else "",
                                    fop_result.legacy_resources,
                                    fop_result.subtitle_failures,
                                ),
                                aside_note,
                            )
                            if file_hot.legacy_cleanup.enabled and file_hot.legacy_cleanup.after_organize:
                                ran = RunSummary()  # (fork, Q610) 清到哪了, 取消时读得到
                                try:
                                    cleanup = await self._auto_clean(
                                        media_file,
                                        library,
                                        fop_result,
                                        file_hot,
                                        legacy_batch,
                                        legacy_ctx,
                                        ran,
                                    )
                                except asyncio.CancelledError:
                                    current = asyncio.current_task()
                                    if i == total and current is not None and current.cancelling():
                                        # (fork, Q610) 最后一个文件已整理提交: 同 Q100 按完成记; 还没动手的清除不再做
                                        while current.cancelling():
                                            current.uncancel()
                                        cancel_after_finish = True
                                        logger.info(
                                            "organize cancel arrived after the last file settled", path=path_str
                                        )
                                        done = bool(ran.moved or ran.skips or ran.failed)
                                        cleanup = (
                                            ran.note() if done else "任务取消, 旧文件清除没有做",
                                            ran.moved,
                                            not done or bool(ran.skips or ran.failed),
                                        )
                                    else:
                                        # 整理已提交: 取消不能让这一行从整理记录里消失, 补写后再抛.
                                        if worklog is not None:
                                            await worklog.record(
                                                WorkResult.MISFIT if as_misfit else WorkResult.ORGANIZED,
                                                number=metadata.number,
                                                source=path_str,
                                                dest=fop_result.dest,
                                                note=_join_notes(organized_note, "任务取消, 旧文件清除可能没做完"),
                                            )
                                        raise
                                cleanup_note, cleaned, problem = cleanup
                                legacy_cleaned += cleaned
                                legacy_problems += int(problem)
                            if worklog is not None:
                                await worklog.record(
                                    WorkResult.MISFIT if as_misfit else WorkResult.ORGANIZED,
                                    number=metadata.number,
                                    source=path_str,
                                    dest=fop_result.dest,
                                    note=_join_notes(organized_note, cleanup_note),
                                )
                            if collect_prune:
                                prune_candidates.update(ancestor_dirs(file_path, library_root=library_root))
                            # 字幕冲突的 path 是留在原处的那条字幕, 不是视频源路径.
                            conflicted += _record_conflicts(
                                conflicts,
                                [
                                    OrganizeConflict(
                                        path=str(item.source),
                                        target=str(item.target),
                                        reason=OrganizeConflictReason.subtitle_target_exists,
                                    )
                                    for item in fop_result.subtitle_conflicts
                                ],
                            )
                        case PlaceOutcome.CONFLICT:
                            # 行不提交新路径, 留在源路径: 下次整理会再次报告, 直到用户自行处理.
                            target = fop_result.conflict_target
                            conflicted += _record_conflicts(
                                conflicts,
                                []
                                if target is None
                                else [
                                    OrganizeConflict(
                                        path=path_str, target=str(target), reason=OrganizeConflictReason.target_exists
                                    )
                                ],
                            )
                            if worklog is not None:
                                await worklog.record(
                                    WorkResult.TARGET_EXISTS,
                                    number=metadata.number,
                                    source=path_str,
                                    dest=target,
                                )
                        case PlaceOutcome.FAILED:
                            logger.warning("organize failed", path=path_str, error=fop_result.error)
                            failed += 1
                            if worklog is not None:
                                await worklog.record(
                                    WorkResult.FAILED,
                                    number=metadata.number,
                                    source=path_str,
                                    dest=fop_result.dest,
                                    note=fop_result.error or "",
                                )
                    await self.report_progress(i, total, file_path.name)
                await self.report_progress(total, total, "done")
            await self._drop_unfinished_pending(pending_ids - settled_ids)

            pruned_dirs = 0
            if prune_candidates:
                pruned_dirs = (await prune_empty_dirs(prune_candidates, library_root=library_root)).removed
        finally:
            if worklog is not None:
                await worklog.finish(await self._remaining(library))

        logger.info(
            "organize completed",
            path=payload.path,
            organized=organized,
            misfit=misfit,
            skipped=skipped,
            already_organized=already_organized,
            conflicted=conflicted,
            failed=failed,
            pruned_dirs=pruned_dirs,
            legacy_cleaned=legacy_cleaned,
            legacy_cleanup_problems=legacy_problems,
            nfo_extra_backups=nfo_extra_backups,
            cancelled_after_finish=cancel_after_finish,
        )

        return TaskResult(
            True,
            result=OrganizeResult(
                organized=organized,
                misfit=misfit,
                skipped=skipped,
                already_organized=already_organized,
                conflicted=conflicted,
                failed=failed,
                pruned_dirs=pruned_dirs,
                conflicts=conflicts,
                legacy_cleaned=legacy_cleaned,
                legacy_cleanup_problems=legacy_problems,
                nfo_extra_backups=nfo_extra_backups,
                cancelled_after_finish=cancel_after_finish,
            ),
        )

    async def _place_and_commit(
        self,
        media_file: MediaFile,
        metadata: Metadata,
        *,
        write_nfo: bool,
        copy_resources: Sequence[DownloadableResource] | None,
        trash_batch: TrashBatch,
        dest_library: Library | None,
        target_library: Library,
        hot: HotSettings,
        web_client: WebClient | None,
        on_cancel_settled: Callable[[FileOperationsResult | None], Awaitable[None]] | None = None,
        legacy_context: LegacyContext | None = None,
    ) -> FileOperationsResult | None:
        """一个文件的「挪动 -> 附属文件 -> 提交数据库路径」: 取消到来时不会停在中间.

        挪动之前被取消照常中止; 一旦意图记录写下、视频即将 / 已经挪走, 取消只让外层等这一个文件做完
        (最多 ``ORGANIZE_SHUTDOWN_GRACE`` 秒) 再传播, 传播前把已做完的结果交给 ``on_cancel_settled`` 补记工作文件.
        超时仍未完成时意图记录留在库里 (启动对账补提交), 收尾任务挂在 handler 上, 下次整理同一文件前先等它.
        """
        media_id = media_file.id
        await wait_detached_organize(media_id)
        gate = _MoveGate()
        work = asyncio.create_task(
            self._place_and_commit_inner(
                media_file,
                metadata,
                gate,
                write_nfo,
                copy_resources,
                trash_batch,
                dest_library,
                target_library,
                hot,
                web_client,
                legacy_context,
            )
        )
        work.add_done_callback(_consume_exception)
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            if not gate.started:
                work.cancel()
                await asyncio.wait({work})
                raise
            done, _ = await asyncio.wait({work}, timeout=ORGANIZE_SHUTDOWN_GRACE)
            if not done:
                logger.error(
                    "organize file did not settle before the shutdown grace ran out; intent kept for reconcile",
                    media_file_id=media_id,
                    grace=ORGANIZE_SHUTDOWN_GRACE,
                )
                if media_id is not None:
                    _DETACHED[media_id] = work
                    work.add_done_callback(lambda _t, mid=media_id: _DETACHED.pop(mid, None))
            elif on_cancel_settled is not None and not work.cancelled() and work.exception() is None:
                try:
                    await on_cancel_settled(work.result())
                except Exception as exc:
                    logger.warning("organize worklog write after cancel failed", error=str(exc))
            raise

    @stall.writes  # (fork, Q425)
    async def _place_and_commit_inner(
        self,
        media_file: MediaFile,
        metadata: Metadata,
        gate: _MoveGate,
        write_nfo: bool,
        copy_resources: Sequence[DownloadableResource] | None,
        trash_batch: TrashBatch,
        dest_library: Library | None,
        target_library: Library,
        hot: HotSettings,
        web_client: WebClient | None,
        legacy_context: LegacyContext | None = None,
    ) -> FileOperationsResult | None:
        media_id = media_file.id
        stale = await self._repo.get_organize_intent(media_id) if media_id is not None else None
        # 待补附属文件的记录 (视频就在库记录的位置) 就是本次整理要做的事, 照常整理; 挪动前会被本次的意图覆盖,
        # 没挪成时恢复原样. 待补但库记录还指着源 (补提交没成) 的, 和其它残留意图一样先对账.
        pending = (
            stale
            if stale is not None
            and stale.phase == INTENT_SIDECARS_PENDING
            and path_key(stale.dest_path) == path_key(media_file.path)
            else None
        )
        if stale is not None and pending is None:
            # 这个文件留着上次没收尾的意图: 先按磁盘实况对账, 不等重启.
            outcome = await reconcile_organize_intent(
                self._repo, stale, safe_dirs=self._safe_dirs, data_dir=self._data_dir
            )
            if outcome is IntentOutcome.KEPT:
                return FileOperationsResult(
                    outcome=PlaceOutcome.FAILED, error="此文件有未收尾的整理意图且状态无法确认, 已跳过, 请人工核对"
                )
            if outcome is IntentOutcome.COMMITTED:
                return FileOperationsResult(outcome=PlaceOutcome.PLACED, dest=Path(stale.dest_path))
        try:
            fop = await apply_file_operations(
                self._repo,
                media_id,
                metadata,
                hot,
                self._resource_store,
                write_nfo=write_nfo,
                copy_resources=copy_resources,
                web_client=web_client,
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermark_dir,
                trash_batch=trash_batch,
                dest_library=dest_library,
                on_move_start=gate.mark,
                legacy_context=legacy_context,
            )
        except IntentWriteError as exc:
            # 意图没写成就没有挪动: 只这一个文件失败, 整批继续.
            logger.error("organize intent write failed, file skipped", media_file_id=media_id, error=str(exc))
            return FileOperationsResult(outcome=PlaceOutcome.FAILED, error=f"整理意图记录写入失败, 未挪动: {exc}")
        if media_id is None:
            return fop
        if gate.started and (fop is None or (fop.dest is None and fop.outcome is not PlaceOutcome.CONFLICT)):
            # 挪动已经开始, 不信 execute_organize 的返回值 (可能是挪完之后才出的错): 按磁盘实况单条对账.
            return await self._settle_by_disk(media_id, fop)
        if fop is None or fop.dest is None:
            # 没有挪动 (冲突 / 失败 / 记录已消失): 意图作废. 原本就是待补记录的恢复原样, 由任务末尾统一收尾.
            if gate.started:
                if pending is not None:
                    await self._restore_intent(pending)
                else:
                    await self._clear_intent(media_id)
            return fop
        try:
            found = await commit_organized_media_file(
                self._repo, media_file, fop.dest, Path(target_library.path), dest_library
            )
        except Exception as exc:
            # 视频已在新位置而路径没提交: 意图记录留着, 启动对账会补上; 这里如实记为失败.
            logger.error(
                "organize commit failed after the file was moved; intent kept for reconcile",
                media_file_id=media_id,
                source=media_file.path,
                dest=str(fop.dest),
                error=str(exc),
                exc_info=exc,
            )
            return FileOperationsResult(
                outcome=PlaceOutcome.FAILED,
                dest=fop.dest,
                error=f"文件已移动到 {fop.dest}, 但数据库路径提交失败 ({exc}); 重启时会按意图记录补提交",
            )
        await self._clear_intent(media_id)
        if not found:
            logger.error(
                "organize commit found no database row for a moved file",
                media_file_id=media_id,
                source=media_file.path,
                dest=str(fop.dest),
            )
            return FileOperationsResult(
                outcome=PlaceOutcome.FAILED,
                dest=fop.dest,
                error=f"文件已移动到 {fop.dest}, 但库内记录已不存在, 未能提交路径",
            )
        return fop

    async def _auto_clean(
        self,
        media_file: MediaFile,
        source_library: Library,
        fop_result: FileOperationsResult,
        hot: HotSettings,
        batch: TrashBatch,
        context: LegacyContext,
        ran: RunSummary,
    ) -> tuple[str, int, bool]:
        """整理成功的这部片: 清除源目录里的旧文件. 返回 (工作记录说明, 挪走的文件数, 是否有没做完的).

        失败只进说明与日志, 不让整理失败; 调用方已持有同库的锁.
        """
        if media_file.id is None or fop_result.dest is None:
            return "", 0, False
        try:
            summary = await clean_after_organize(
                self._repo,
                media_file_id=media_file.id,
                source_library=source_library,
                placed=fop_result.dest,
                hot=hot,
                batch=batch,
                data_dir=self._data_dir,
                known_titles=context.known_titles,
                video_extensions=context.video_extensions,
                ran=ran,
            )
        except Exception as exc:
            logger.error(
                "legacy cleanup after organize failed", media_file_id=media_file.id, error=str(exc), exc_info=exc
            )
            return f"旧文件清除出错: {exc}", 0, True
        if summary is None:
            return "", 0, False
        if summary.skips or summary.failed:
            logger.warning(
                "legacy cleanup after organize incomplete",
                media_file_id=media_file.id,
                moved=summary.moved,
                skips=[(item.reason.value, str(item.path), item.detail) for _n, item in summary.skips],
            )
        return summary.note(), summary.moved, bool(summary.skips or summary.failed)

    async def _settle_by_disk(self, media_id: int, fop: FileOperationsResult | None) -> FileOperationsResult | None:
        """挪动已开始但调用没给出目标: 按磁盘实况单条对账, 确认没挪才清意图."""
        intent = await self._repo.get_organize_intent(media_id)
        if intent is None:
            return fop
        outcome = await reconcile_organize_intent(
            self._repo, intent, safe_dirs=self._safe_dirs, enqueue=False, data_dir=self._data_dir
        )
        if outcome is IntentOutcome.COMMITTED:
            return FileOperationsResult(
                outcome=PlaceOutcome.FAILED,
                dest=Path(intent.dest_path),
                error=f"整理返回失败 ({fop.error if fop else '无结果'}), 但文件已在 {intent.dest_path}, 已按磁盘实况提交路径",
            )
        if outcome is IntentOutcome.KEPT:
            return FileOperationsResult(
                outcome=PlaceOutcome.FAILED,
                error=f"整理被打断, 源与目标状态无法确认, 已保留意图记录待核对: {intent.dest_path}",
            )
        return fop

    async def _restore_intent(self, intent: OrganizeIntent) -> None:
        """补排的整理没挪成: 把待补记录改回本次覆盖之前的样子 (阶段本来就保留着)."""
        try:
            await self._repo.begin_organize_intent(
                intent.media_file_id,
                source_path=intent.source_path,
                dest_path=intent.dest_path,
                library_root=intent.library_root,
                dest_library_id=intent.dest_library_id,
                move_mode=intent.move_mode,
            )
        except Exception as exc:
            task_issues.warn("恢复整理记录", intent.dest_path.rsplit("/", 1)[-1], exc)  # (fork)
            logger.error(
                "organize intent restore failed", media_file_id=intent.media_file_id, error=str(exc), exc_info=exc
            )

    async def _drop_unfinished_pending(self, media_file_ids: set[int]) -> None:
        """任务正常跑完, 开始时就待补附属文件、却没整理成功的文件 (被跳过 / 失败): 清掉标记, 工作文件写一行.

        不清就一直挂着: 每次启动对账再排一个整理, 同样被跳过, 永远收不了尾 (原因已在本次整理的记录里).
        库根不可达 (NAS 没连上) 或视频已挪到目标而库记录未提交 (等对账补提交) 的保留.
        """
        for media_file_id in sorted(media_file_ids):
            try:
                await self._drop_one_unfinished_pending(media_file_id)
            except Exception as exc:
                task_issues.warn("收尾未整理成的文件 (下次启动再处理)", f"文件 {media_file_id}", exc)  # (fork)
                # 一条出错不影响其它条, 也不让任务失败; 标记留着, 下次启动对账再处理.
                logger.error(
                    "dropping unfinished pending intent failed",
                    media_file_id=media_file_id,
                    error=str(exc),
                    exc_info=exc,
                )

    async def _drop_one_unfinished_pending(self, media_file_id: int) -> None:
        intent = await self._repo.get_organize_intent(media_file_id)
        if intent is None or intent.phase != INTENT_SIDECARS_PENDING:
            return
        if not await path_is_dir(Path(intent.library_root)):
            return  # 库根不可达 (NAS 没连上): 无从确认, 保留
        media = await self._repo.get_media_file(media_file_id)
        if (
            media is not None
            and path_key(media.path) != path_key(intent.dest_path)
            and await existing_disk_path(Path(intent.dest_path), follow_symlinks=False) is not None
        ):
            return  # 视频已在目标、库记录还指着源: 等对账补提交
        source_library = await self._repo.get_library(media.library_id) if media is not None else None
        await _note_intent_problem(
            intent,
            self._safe_dirs,
            media.number if media is not None else None,
            "整理被打断后补写 NFO / 链接 / 图片的整理没有完成 (被跳过或失败, 原因见本次整理的记录), "
            "已清除待补标记, 请核对后手动整理",
            source_library=source_library,
            always=True,
            data_dir=self._data_dir,
        )
        await self._clear_intent(media_file_id)

    async def _clear_intent(self, media_file_id: int) -> None:
        try:
            await self._repo.clear_organize_intent(media_file_id)
        except Exception as exc:
            task_issues.warn("清整理记录 (监控和刷新会暂时绕过这个文件)", f"文件 {media_file_id}", exc)  # (fork)
            # 记录残留不会丢数据 (对账按磁盘实况处置), 但会让监控 / 刷新绕过这一行, 必须留下痕迹.
            logger.error("organize intent clear failed", media_file_id=media_file_id, error=str(exc), exc_info=exc)

    async def _remaining(self, library: Library) -> list[RemainingFile]:
        """本库仍有记录的文件 (没整理完的), 按路径排序."""
        assert library.id is not None
        rows = await self._repo.list_media_files(library_id=library.id, limit=None)
        return sorted(
            (RemainingFile(path=row.path, scraped=row.metadata_id is not None) for row in rows),
            key=lambda item: item.path,
        )


def _record_conflicts(conflicts: list[OrganizeConflict], entries: Sequence[OrganizeConflict]) -> int:
    """登记未处理的目标, 返回条数; 列表达到上限后只计数, 差额只留在任务日志里."""
    conflicts.extend(entries[: max(0, ORGANIZE_CONFLICT_LIMIT - len(conflicts))])
    return len(entries)


def _add_resource_ref(url: str, live_urls: set[str], live_hashes: set[str]) -> None:
    if not url:
        return
    url_hash = internal_url_hash(url)
    if url_hash is not None:
        live_hashes.add(url_hash)
    else:
        live_urls.add(url)


add_resource_ref = _add_resource_ref

LIVE_REFS_PAGE = 500
"""(fork) ``collect_live_resource_refs`` 每批读多少行."""


async def collect_live_resource_refs(repo: Repository) -> tuple[set[str], set[str]]:
    """Metadata 与 Actor 仍引用的资源: (外部 URL 集合, 内部 ``/api/resources/{hash}`` 的 hash 集合).

    (fork) 只取地址那几列, 按 id 分批 (整行读全库太慢). 清理任务按这份结果删图, 弃置的影片与全部演员都要算进来.
    """
    live_urls: set[str] = set()
    live_hashes: set[str] = set()
    after = -1
    # 收集 Metadata 仍引用的 locator / url_hash.
    while True:
        films = await repo.film_resource_ref_page(after, LIVE_REFS_PAGE)
        for _id, film in films:
            for u in (*film.poster_urls, *film.thumb_urls, *film.trailer_urls):
                _add_resource_ref(u, live_urls, live_hashes)
            for site_urls in film.extrafanart_urls.values():
                for u in site_urls:
                    _add_resource_ref(u, live_urls, live_hashes)
                live_urls.update(archive_refs(site_urls))  # (fork) 下架片剧照存档兜底: 存档副本的资源键也算被引用
        if len(films) < LIVE_REFS_PAGE:
            break
        after = films[-1][0]

    after = -1
    # 收集 Actor 头像 URL.
    while True:
        actors = await repo.actor_image_rows(after, LIVE_REFS_PAGE)
        for _id, _name, image_urls in actors:
            for u in image_urls or []:
                _add_resource_ref(u, live_urls, live_hashes)
        if len(actors) < LIVE_REFS_PAGE:
            break
        after = actors[-1][0]
    return live_urls, live_hashes


class CleanupHandler(TaskHandler[CleanupPayload, CleanupResult]):
    """不因缺少 MediaFile 而删除 Metadata."""

    def __init__(
        self,
        repo: Repository,
        resource_store: ResourceStore,
        video_info: VideoInfoConfig | None = None,
        hot_source: HotSource | None = None,
    ):
        super().__init__(payload_t=CleanupPayload, result_t=CleanupResult)
        self._hot_source = hot_source
        self._repo = repo
        self._video_info = video_info
        self._resource_store = resource_store

    async def handle(self, payload: CleanupPayload) -> TaskResult[CleanupResult]:
        files_removed = 0
        files_kept = 0
        resources_removed = 0

        # 删除磁盘上不存在的 MediaFile 记录.
        if payload.remove_missing_files:
            by_library: dict[int, list[MediaFile]] = {}
            for mf in await self._repo.list_media_files(limit=None):
                by_library.setdefault(mf.library_id, []).append(mf)
            removed: list[RemovedMediaFiles] = []
            for library_id, rows in by_library.items():
                verdict = await judge_missing(
                    await self._repo.get_library(library_id), rows, total=len(rows), basis=RemovalBasis.SIGHT
                )
                for mf in verdict.removable:
                    assert mf.id is not None
                    # 路径已被整理改走或有未收尾的整理意图的行不删.
                    if gone := await self._repo.delete_missing_media_file(mf.id, mf.path):
                        files_removed += gone.count
                        removed.append(gone)
                if verdict.held:
                    files_kept += len(verdict.held)
                    logger.warning(
                        "missing files kept in db",
                        library_id=library_id,
                        held=len(verdict.held),
                        total=len(rows),
                        reasons=verdict.reasons,
                    )
            await recheck_after_removal(self._repo, self._video_info, removed)

        # 删除不被 Metadata / Actor URL 引用的 Resource.
        if payload.remove_unreferenced_resources:
            live_urls, live_hashes = await collect_live_resource_refs(self._repo)
            # 测试模式开着或账本里还有可撤回记录时, 带落盘记录的行不动 (撤回后库里那份会消失, 本机文件是唯一的一份)
            hot = self._hot_source.hot() if self._hot_source is not None else None
            skip, ledger_open = await sweep_test_mode_state(hot)
            resources_removed = await self._resource_store.purge_unreferenced(
                live_urls, live_hashes, protect_placed=skip or ledger_open
            )
            # resources-sr 里没有任何记录登记的成品 (记录已删、输出格式换了遗留的) 一并清掉, 计入 resources_removed.
            orphan_products, _ = await self._resource_store.purge_orphan_products()
            resources_removed += orphan_products

        logger.info(
            "cleanup completed",
            files_removed=files_removed,
            files_kept=files_kept,
            resources_removed=resources_removed,
        )

        return TaskResult(
            True,
            result=CleanupResult(
                files_removed=files_removed, files_kept=files_kept, resources_removed=resources_removed
            ),
        )
