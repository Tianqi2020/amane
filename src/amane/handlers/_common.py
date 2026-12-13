from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..build_info import code_version
from ..db import Library, MediaFileStatus
from ..db.repos import StageEntry
from ..library import LibraryHit, LibraryScan, judge_companion_subtitles
from ..library.rules import media_file_size
from ..media.video_probe import VideoSize, probe_video_size
from ..observability import current, get_task_id
from ..observability.provenance import ProvenanceStage, snapshots
from ..parsing import StereoFormat, effective_definition, effective_stereo_format, file_phase_from_path
from ..parsing.subtitle_language import SubtitleVerdict
from ..utils.oshash import compute_oshash
from ..utils.threads import existing_disk_path, in_thread
from .duration_review import check_durations

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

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


def _maybe_file(f: Path) -> bool:
    """常规文件或符号链接 (含断链) 视为文件入口; 目录不产出."""
    return f.is_file() or f.is_symlink()


@in_thread
def scan_library(scan_dir: Path, *, recursive: bool, scan: LibraryScan) -> list[LibraryHit]:
    """目录本身与回收目录不产出."""
    glob_pattern = "**/*" if recursive else "*"
    hits: list[LibraryHit] = []
    # 跳过目录与回收目录; 其余按规则分类.
    for file_path in scan_dir.glob(glob_pattern):
        if not _maybe_file(file_path):
            continue
        kind = scan.classify(file_path)
        if kind is None:
            continue
        hits.append(LibraryHit(file_path, kind))
    return hits


async def register_media_file(
    repo: Repository, library_id: int, path: Path, *, library: Library | None = None, scan_hit: LibraryHit | None = None
) -> MediaFile:
    """登记时读取一次视频画面大小与片长 (只读容器头, 读不出留空); 指纹由刮削按需计算."""
    if scan_hit is not None:
        size = scan_hit.size
        # 命中里的 has_companion_subtitle 只说明有关联字幕文件; 中字还要正文判为中文.
        found = scan_hit.has_companion_subtitle
    else:
        size = await media_file_size(path)
        found = True
    has_external_subtitle = (
        found and library is not None and await judge_external_subtitle(path, library.subtitle_extensions)
    )
    video_size = await probe_video_size(path)
    return await repo.create_media_file(
        library_id=library_id,
        path=str(path),
        size=size,
        has_external_subtitle=has_external_subtitle,
        video_width=video_size.width if video_size is not None else None,
        video_height=video_size.height if video_size is not None else None,
        video_frame_rate=video_size.frame_rate if video_size is not None else None,
        duration=video_size.duration if video_size is not None else None,
    )


def effective_stereo(media: MediaFile, *, is_vr: bool) -> StereoFormat | None:
    """有效立体排布: 手动值优先, 否则仅 VR 条目且有实测宽高时按比例猜测."""
    size = (
        VideoSize(width=media.video_width, height=media.video_height)
        if media.video_width is not None and media.video_height is not None
        else None
    )
    return effective_stereo_format(media.stereo_format, size, is_vr)


def effective_format3d(media: MediaFile, *, is_vr: bool) -> str | None:
    """写进 NFO 的 3D 格式三态: 具体格式的值 / ``"NONE"`` (只有手动设为 NONE) / None (未知, 不碰 NFO 里已有的值).

    非 VR 条目没有手动值时也是未知: 别的工具写的 ``<format3d>`` 可能是对的, 只是条目没打 VR 标签.
    """
    effective = effective_stereo(media, is_vr=is_vr)
    return None if effective is None else effective.value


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


async def judge_external_subtitle(
    video_path: Path, subtitle_extensions: Sequence[str], *, previous: bool | None = None
) -> bool:
    """视频是否有判为中文的关联外挂字幕 (中字的唯一依据); 文件名里的「中字」「-C」不算.

    每份字幕的判定与依据 (编码、汉字比、假名比) 记一行日志: 结论与库里原值 (``previous``) 不同时记 info,
    读不出的记 warning 并带路径与原因, 其余记 debug.
    """
    report = await judge_companion_subtitles(video_path, subtitle_extensions)
    found = report.has_chinese
    for subtitle, judgement in report.files:
        fields = {
            "video": str(video_path),
            "subtitle": str(subtitle),
            "verdict": judgement.verdict.value,
            "encoding": judgement.encoding,
            "han_ratio": round(judgement.han_ratio, 3),
            "kana_ratio": round(judgement.kana_ratio, 3),
            "letters": judgement.letters,
            "reason": judgement.reason,
        }
        if judgement.verdict is SubtitleVerdict.UNREADABLE:
            logger.warning("external subtitle unreadable", **fields)
        elif previous is not None and previous != found:
            logger.info("external subtitle judged", **fields)
        else:
            logger.debug("external subtitle judged", **fields)
    if not report.files and previous:
        logger.info("external subtitle gone", video=str(video_path))
    return found


async def refresh_external_subtitle(repo: Repository, media: MediaFile, library: Library) -> None:
    """按视频当前所在目录检查一次外挂字幕, 写回 ``MediaFile.has_external_subtitle``.

    库 ``subtitle_extensions`` 为空表示关闭发现, 此时写入假值, 早先命中的角标随之熄灭.
    """
    found = await judge_external_subtitle(
        Path(media.path), library.subtitle_extensions or [], previous=media.has_external_subtitle
    )
    if media.id is None:
        return
    media.has_external_subtitle = found
    await repo.update_media_file(media.id, has_external_subtitle=found)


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
