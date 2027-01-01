from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures
from ..build_info import code_version
from ..concurrency import stall  # (fork, Q425)
from ..db import Library, MediaFileStatus
from ..db.repos import StageEntry
from ..library import (
    LibraryHit,
    LibraryScan,
    SubtitleFile,
    judge_subtitle_files,
    list_companion_subtitles,
)
from ..library.presence import confirm_missing
from ..library.rules import media_file_size
from ..media.video_probe import VideoSize, probe_video_size
from ..observability import current, get_task_id
from ..observability.provenance import ProvenanceStage, snapshots
from ..parsing import StereoFormat, effective_definition, effective_stereo_format, file_phase_from_path, parse_file_info
from ..parsing.subtitle_language import SubtitleVerdict
from ..utils.oshash import compute_oshash
from ..utils.path import nfc_path
from ..utils.threads import existing_disk_path, walk_in_thread
from .duration_review import check_durations
from .protocol import TaskResult  # (fork, Q425)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from typing import Any

    from ..config import HotSettings, VideoInfoConfig
    from ..db.models import MediaFile
    from ..db.repo_types import MediaFileUpdates
    from ..db.repository import Repository

logger = structlog.get_logger()


async def record_provenance(
    repo: Repository, metadata_id: int, hot: HotSettings, stages: Iterable[ProvenanceStage]
) -> None:
    """记下这次任务各步骤实际使用的那份设置 (``hot`` 取处理器 / 任务取到的配置, 不取全局最新值) 与代码版本.

    来历只用于事后追查, 写入失败不影响所在任务.
    """
    await record_provenance_by_stage(repo, metadata_id, dict.fromkeys(stages, hot))


async def record_provenance_by_stage(
    repo: Repository,
    metadata_id: int,
    hots: Mapping[ProvenanceStage, HotSettings],
    *,
    drop: Collection[ProvenanceStage] = (),
) -> None:
    """同 ``record_provenance``, 但每个步骤各带它实际用的那份设置 (任务中途设置变了, 各步骤可以不同).

    ``drop`` 里的步骤本次没执行, 删掉它们的旧记录.
    """
    try:
        if not hots and not drop:
            return
        entries: dict[str, StageEntry] = {}
        for hot, stages in _group_by_hot(hots):
            for stage, snap in snapshots(hot, stages).items():
                entries[stage.value] = StageEntry(fingerprint=snap.fingerprint, values=snap.values)
        await repo.record_provenance(
            metadata_id,
            code_version=code_version(),
            task_id=get_task_id(),
            stages=entries,
            drop=[stage.value for stage in drop],
        )
    except Exception as exc:
        current().warning("provenance write failed", metadata_id=metadata_id, error=str(exc))


def _group_by_hot(hots: Mapping[ProvenanceStage, HotSettings]) -> list[tuple[HotSettings, list[ProvenanceStage]]]:
    """同一份设置对象的步骤合并, 只脱敏 / 展平一次."""
    groups: list[tuple[HotSettings, list[ProvenanceStage]]] = []
    for stage, hot in hots.items():
        for known, members in groups:
            if known is hot:
                members.append(stage)
                break
        else:
            groups.append((hot, [stage]))
    return groups


class LibraryTaskLocks:
    """同库 ORGANIZE 与 DELETE 共用, 执行期串行."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    async def get(self, library_id: int) -> asyncio.Lock:
        async with self._guard:
            lock = self._locks.get(library_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[library_id] = lock
            return lock


async def stalled_library(repo: Repository, library_ids: Iterable[int], *, extra: Iterable[str] = ()) -> str | None:
    """(fork, Q425) 这些库 (或 ``extra`` 目录) 有读写卡住时返回库名 (或目录)."""
    if not stall.stuck():
        return None
    for folder in extra:
        if folder and stall.held_up([folder]):
            return folder
    for library_id in sorted(set(library_ids)):
        library = await repo.get_library(library_id)
        if library is not None and stall.held_up(library.roots):
            return library.name
    return None


async def stalled_postpone(
    repo: Repository, library_ids: Iterable[int], *, extra: Iterable[str] = ()
) -> TaskResult[Any] | None:
    """(fork, Q425) 写任务起跑前调: 卡住的库不再起新的写, 任务原样放回队列, 过一阵再来."""
    name = await stalled_library(repo, library_ids, extra=extra)
    if name is None:
        return None
    return TaskResult(success=False, postpone=f"片库「{name}」读写卡住, 恢复后再做")


def _maybe_file(f: Path) -> bool:
    """常规文件或符号链接 (含断链) 视为文件入口; 目录不产出."""
    return f.is_file() or f.is_symlink()


@walk_in_thread
def scan_library(scan_dir: Path, *, recursive: bool, scan: LibraryScan) -> list[LibraryHit]:
    """目录本身与回收目录不产出."""
    glob_pattern = "**/*" if recursive else "*"
    hits: list[LibraryHit] = []
    # 跳过目录与回收目录; 其余按规则分类.
    for file_path in scan_dir.glob(glob_pattern):
        stall.beat()  # (fork, Q425)
        if not _maybe_file(file_path):
            continue
        kind = scan.classify(file_path)
        if kind is None:
            continue
        hits.append(LibraryHit(file_path, kind))
    return hits


def path_number(path: Path) -> str | None:
    """(fork) 文件名解析出的番号; 解析不了为 ``None``."""
    try:
        return parse_file_info(str(path)).number
    except Exception:  # 解析器认不出的怪名字不该挡住登记
        logger.debug("cannot parse number", path=str(path), exc_info=True)
        return None


async def register_media_file(
    repo: Repository, library_id: int, path: Path, *, library: Library | None = None, scan_hit: LibraryHit | None = None
) -> MediaFile:
    """登记时读取一次视频画面大小与片长 (只读容器头, 读不出留空); 指纹由刮削按需计算.

    有库时同时判定关联外挂字幕: 走扫描的命中自带字幕 (遍历里已建好索引), 否则列一次同目录.
    """
    size = scan_hit.size if scan_hit is not None else await media_file_size(path)
    state: ExternalSubtitleState | None = None
    if library is not None:
        with contextlib.suppress(OSError):  # (fork) 读不出: 留空, 下次扫描再判 (原因已记)
            state = await judge_external_subtitle(
                path,
                library.subtitle_extensions,
                previous=None,
                files=scan_hit.subtitles if scan_hit is not None else None,
            )
    video_size = await probe_video_size(path)
    return await repo.create_media_file(
        library_id=library_id,
        path=str(path),
        number=path_number(path),  # (fork) 成果清单等按它认片
        size=size,
        video_width=video_size.width if video_size is not None else None,
        video_height=video_size.height if video_size is not None else None,
        video_frame_rate=video_size.frame_rate if video_size is not None else None,
        duration=video_size.duration if video_size is not None else None,
        has_external_subtitle=state.has_external_subtitle if state is not None else False,
        chinese_subtitle=state.chinese_subtitle if state is not None else None,
        subtitle_judgement=state.judgement if state is not None else None,
    )


async def find_moved_row(repo: Repository, library: Library, path: Path, size: int | None) -> MediaFile | None:
    """(fork, Q506) ``path`` 上这个还没登记的文件是不是库里某一行的文件移过来的 (换了目录): 是就返回那一行, 调用方只改它的路径,
    行上的影片关联、手改番号、立体排布、整理记录等照旧.

    监视、扫描、启动补登记都可能把一次移动看成「删一个、多一个」. 认定要求: 同库、大小相同、文件名相同 (不分大小写)、按两个路径解析出的
    番号相同、原路径确认不在了、行上记过指纹的指纹也相同, 且只有一行符合. 换目录同时改了名的不认.
    """
    if library.id is None or not size:
        return None
    name, number = path.name.casefold(), path_number(path)
    found: list[MediaFile] = []
    for row in await repo.list_media_files_by_size(library.id, size):
        old = Path(row.path)
        if (
            row.id is None
            or nfc_path(row.path) == nfc_path(str(path))
            or old.name.casefold() != name
            or path_number(old) != number
            or await repo.has_unfinished_move(row.id)
        ):
            continue
        if not (await confirm_missing({0: row.path}, library.root_for(row.path))).absent:
            continue
        if row.oshash is not None and row.oshash != await compute_oshash(path):
            continue
        found.append(row)
    return found[0] if len(found) == 1 else None


def effective_stereo(media: MediaFile, *, is_vr: bool) -> StereoFormat | None:
    """有效立体排布: 手动值优先, 否则仅 VR 条目且有实测宽高时按比例猜测."""
    size = (
        VideoSize(width=media.video_width, height=media.video_height)
        if media.video_width is not None and media.video_height is not None
        else None
    )
    return effective_stereo_format(media.stereo_format, size, is_vr)


def effective_format3d(media: MediaFile) -> str | None:
    """写进 NFO 的 3D 格式三态: 具体格式的值 / ``"NONE"`` (只有手动设为 NONE) / None (没手选, 不碰 NFO 里已有的值).

    (fork) 只认用户手动选的值 (用户 12-08: 3D 格式由他手动选): 按宽高比猜的只在界面显示 (``effective_stereo``), 不写进 NFO.
    """
    return None if media.stereo_format is None else media.stereo_format.value


async def sync_effective_definition(repo: Repository, media: MediaFile, *, is_vr: bool) -> str | None:
    """按条目当前的 VR 状态与实测宽高现算有效分辨率; 与存的列不同时顺手写回, 并返回现算值.

    VR 标签可在手动编辑、分类规则改名合并、重新刮削改了标签后变化, 那些路径不重算列, 要用到分辨率的整理与更新文件标记在这里兜底.
    """
    size = (
        VideoSize(width=media.video_width, height=media.video_height)
        if media.video_width is not None and media.video_height is not None
        else None
    )
    current = effective_definition(
        size, file_phase_from_path(media.path)["definition"], is_vr=is_vr, manual_stereo_format=media.stereo_format
    )
    if current != media.definition and media.id is not None:
        await repo.update_media_file(media.id, definition=current)
        media.definition = current
    return current


async def refresh_video_info(
    repo: Repository, media: MediaFile, video_info: VideoInfoConfig | None = None
) -> VideoSize | None:
    """强制重读视频画面大小、帧率与片长并写回 (同步重算有效分辨率); 读不出时保留原有实测值并返回 None; 片长读不出时保留原值.

    登记与库扫描由 ``register_media_file`` 与 ``RefreshHandler`` 自行读取; 本函数供显式更新文件标记使用.
    """
    video_size = await probe_video_size(Path(media.path))
    if video_size is None or media.id is None:
        return None
    updates: MediaFileUpdates = {
        "video_width": video_size.width,
        "video_height": video_size.height,
        "video_frame_rate": video_size.frame_rate,
    }
    if video_size.duration is not None:
        updates["duration"] = video_size.duration
    previous_duration = media.duration
    updated = await repo.update_media_file(media.id, **updates)
    if updated is not None:
        media.duration = updated.duration
        media.video_width = updated.video_width
        media.video_height = updated.video_height
        media.video_frame_rate = updated.video_frame_rate
        media.definition = updated.definition
        if video_info is not None and updated.metadata_id is not None and updated.duration != previous_duration:
            try:
                await check_durations(repo, video_info, [updated.metadata_id])  # 时长变了: 重新核对片长
            except Exception:
                # 画面大小与时长已写好, 核对失败不让这一项失败; 下一次扫描 / 启动 / 改容差时的核对会补上.
                logger.warning("duration check after video info refresh failed", media_file_id=media.id, exc_info=True)
    return video_size


@dataclass(frozen=True, slots=True)
class ExternalSubtitleState:
    """一次外挂字幕检查的三层结果: 有关联文件 (事实)、正文判中文 (判定)、判定记录."""

    has_external_subtitle: bool
    chinese_subtitle: bool
    judgement: dict[str, Any]

    @property
    def has_subtitle(self) -> bool:
        """这次检查得到的中字生效值 (与 ``MediaFile.has_subtitle`` 同口径: 已判定取判定)."""
        return self.chinese_subtitle

    def changes_for(self, media: MediaFile) -> MediaFileUpdates:
        """与库里现值不同的部分; 沿用旧记录时判定记录不变, 不产生写入."""
        changes: MediaFileUpdates = {}
        if media.has_external_subtitle != self.has_external_subtitle:
            changes["has_external_subtitle"] = self.has_external_subtitle
        if media.chinese_subtitle != self.chinese_subtitle:
            changes["chinese_subtitle"] = self.chinese_subtitle
        if media.subtitle_judgement != self.judgement:
            changes["subtitle_judgement"] = self.judgement
        return changes


async def judge_external_subtitle(
    video_path: Path,
    subtitle_extensions: Sequence[str],
    *,
    previous: Mapping[str, Any] | None = None,
    files: Sequence[SubtitleFile] | None = None,
) -> ExternalSubtitleState:
    """视频同目录关联外挂字幕: 有没有 (第一层事实) 与正文是否中文 (判定); 文件名里的「中字」「-C」不算.

    ``files`` 是库扫描已经建好索引得到的字幕 (``LibraryHit.subtitles``), 缺省时列一次同目录.
    ``previous`` 是库里已有的判定记录: 字幕文件集合 (路径 / size / mtime_ns) 与规则版本都没变就沿用, 不重读.
    重新判定的每份字幕记日志 (编码、各比例、原因); 读不出的记 warning 并带路径与原因, 其余记 info.
    (fork) 字幕目录读不出抛 ``OSError``: 调用方保留库里原来的结论.
    """
    if files is None:
        try:
            files = await list_companion_subtitles(video_path, subtitle_extensions)
        except OSError as exc:
            logger.warning(
                "subtitle directory unreadable, keeping stored result", video=str(video_path), error=str(exc)
            )
            failures.note("subtitle_dir", "字幕目录读不出, 中字标记保持原样", exc, hint="下次扫描会再读")
            raise
        failures.ok("subtitle_dir")
    result = await judge_subtitle_files(
        files, enabled=bool(subtitle_extensions), previous=previous, extensions=subtitle_extensions
    )
    if not result.reused:
        for entry in result.record["files"]:
            fields = {"video": str(video_path), **entry}
            if entry["verdict"] == SubtitleVerdict.UNREADABLE.value:
                logger.warning("external subtitle unreadable", **fields)
            else:
                logger.info("external subtitle judged", **fields)
        logger.info("external subtitle outcome", video=str(video_path), outcome=result.record["outcome"])
    return ExternalSubtitleState(bool(files), result.chinese, result.record)


async def refresh_external_subtitle(repo: Repository, media: MediaFile, library: Library) -> None:
    """按视频当前所在目录检查一次外挂字幕, 写回 ``has_external_subtitle`` / ``chinese_subtitle`` / ``subtitle_judgement``.

    库 ``subtitle_extensions`` 为空表示关闭发现, 此时记 ``disabled`` 并写入假值, 早先命中的角标随之熄灭.
    """
    try:
        state = await judge_external_subtitle(
            Path(media.path), library.subtitle_extensions or [], previous=media.subtitle_judgement
        )
    except OSError:  # (fork) 读不出: 库里原来的结论不动
        return
    if media.id is None:
        return
    changes = state.changes_for(media)
    if not changes:
        return
    media.has_external_subtitle = state.has_external_subtitle
    media.chinese_subtitle = state.chinese_subtitle
    media.subtitle_judgement = state.judgement
    await repo.update_media_file(media.id, **changes)


async def inherit_scrape(repo: Repository, occupant: MediaFile, media: MediaFile, *, identity: bool = True) -> None:
    """``media`` 的文件落到了 ``occupant`` 登记的路径上: 占用行缺少的刮削字段从 ``media`` 补上, 已有的不动.

    (fork) ``identity`` 为假 (改名换了番号) 时不带番号、影片关联和状态."""
    assert occupant.id is not None
    updates: MediaFileUpdates = {}
    if identity and occupant.metadata_id is None and media.metadata_id is not None:
        updates["metadata_id"] = media.metadata_id
        updates["status"] = media.status
    if occupant.oshash is None and media.oshash is not None:
        updates["oshash"] = media.oshash
    if identity and occupant.number is None and media.number is not None:
        updates["number"] = media.number
    if occupant.mosaic is None and media.mosaic is not None:
        updates["mosaic"] = media.mosaic
    if updates:
        await repo.update_media_file(occupant.id, **updates)


async def ensure_oshash(repo: Repository, media: MediaFile) -> str | None:
    """已有指纹直接返回; 计算失败留 None, 不阻断刮削."""
    if media.oshash is not None:
        return media.oshash
    disk = await existing_disk_path(Path(media.path))
    if disk is None:
        return None
    media_hash = await compute_oshash(disk)
    if media_hash is None or media.id is None:
        return None
    updated = await repo.update_media_file(media.id, oshash=media_hash)
    return updated.oshash if updated is not None else media_hash


async def finalize_media_file(repo: Repository, media_file_id: int | None, metadata_id: int | None) -> None:
    """media_file_id 为 None 时静默跳过."""
    if media_file_id is None:
        return
    await repo.update_media_file(media_file_id, status=MediaFileStatus.SCRAPED, metadata_id=metadata_id)
