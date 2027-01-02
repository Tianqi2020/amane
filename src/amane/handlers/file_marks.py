"""更新文件标记: 视频换了版本或加了字幕后, 就地校正 NFO 里文件相关的标签与 poster / thumb 的角标水印.

不联网刮削 (取图时 Resource 本地没有才按整理同样的方式 acquire), 不改文件名, 不改 Metadata 与 ``MediaFile.path``,
只动 poster 与 thumb (fanart、extrafanart、预告片不碰). 图片一律用 Resource 里的无水印原图重做:
库里的图片可能是别的工具 (MDCx) 打过旧水印的成品, 在其上叠加会得到两层水印.
"""

from collections.abc import Sequence
from dataclasses import replace
from enum import StrEnum
from pathlib import Path

import structlog
from pydantic import BaseModel, Field

from .. import failures
from ..concurrency import stall  # (fork, Q425)
from ..config import HotSettings
from ..db.models import Library, MediaFile, Metadata
from ..db.repository import Repository
from ..enums import WatermarkTarget
from ..library import TrashBatch, TrashBatchKind
from ..library.outputs import media_arg, owned_by
from ..media import ResourceStore
from ..media.nfo_marks import FileMarksNfoOutcome, nfo_exists, patch_nfo_file_marks
from ..media.placeholders import size_policy_from_config
from ..net.http import WebClient
from ..observability.recorder import get_task_id
from ..organize import ResolvedPaths, normalize_link_template, resolve_companion_paths
from ..parsing import (
    ContentType,
    FileInfo,
    StereoFormat,
    frame_rate_label,
    media_file_info,
    nfo_definition_label,
    nominal_frame_rate,
)
from ..sources.resource_context import resource_context, sites_from_raw
from ..utils.settle import write_in_thread
from ..utils.threads import existing_disk_path, path_exists
from ._common import (
    effective_format3d,
    effective_stereo,
    refresh_external_subtitle,
    refresh_video_info,
    sync_effective_definition,
)
from .file import LibraryImagePlacer, PlaceResult, acquire_first_local
from .models import FileMarksImageOutcome

ALERT_GROUP = "file_marks"
"""(fork, Q556) 告警栏里「文件标记没更新成」这一组."""

logger = structlog.get_logger()


class FileMarksItem(BaseModel):
    """一个视频的处理结果."""

    id: int | None
    path: str
    has_subtitle: bool = Field(
        description="重新检测后的中字相位 (同目录有关联外挂字幕且正文判为中文; 文件名里的标记不算)"
    )
    definition: str | None = Field(description="有效分辨率档位 (实测优先, 否则文件名标记)")
    frame_rate: int | None = Field(description="标称帧率 (整数 fps), 读不出为空")
    stereo_format: StereoFormat | None = Field(description="有效立体排布, 无 / 未知为空")
    nfo: FileMarksNfoOutcome
    nfo_added: list[str] = Field(default_factory=list, description="NFO 新增的标签值")
    nfo_removed: list[str] = Field(default_factory=list, description="NFO 删除的标签值")
    images: FileMarksImageOutcome
    poster: FileMarksImageOutcome | None = Field(default=None, description="海报自己的结果 (没有处理到为空)")
    thumb: FileMarksImageOutcome | None = Field(default=None, description="缩略图自己的结果 (没有处理到为空)")
    notes: list[str] = Field(default_factory=list, description="失败或跳过的原因")


class _ImageOutcome(StrEnum):
    WRITTEN = "written"
    UNCHANGED = "unchanged"
    NO_SOURCE = "no_source"
    NO_TARGET = "no_target"
    FAILED = "failed"


class _ImageReport(BaseModel):
    outcome: _ImageOutcome
    note: str | None = None


def summarize_images(reports: Sequence[_ImageReport]) -> FileMarksImageOutcome:
    """两张图 (poster、thumb) 的结果汇总成一个桶: 有失败 → failed; 有写入 → updated; 有相同 → unchanged; 其余全是跳过时, 有无源的 → 无源, 否则 → 库里没有目标图."""
    outcomes = {report.outcome for report in reports}
    if _ImageOutcome.FAILED in outcomes:
        return FileMarksImageOutcome.FAILED
    if _ImageOutcome.WRITTEN in outcomes:
        return FileMarksImageOutcome.UPDATED
    if _ImageOutcome.UNCHANGED in outcomes:
        return FileMarksImageOutcome.UNCHANGED
    if _ImageOutcome.NO_SOURCE in outcomes:
        return FileMarksImageOutcome.SKIPPED_NO_SOURCE
    return FileMarksImageOutcome.SKIPPED_NO_TARGET


_REPORT_TO_OUTCOME = {
    _ImageOutcome.WRITTEN: FileMarksImageOutcome.UPDATED,
    _ImageOutcome.UNCHANGED: FileMarksImageOutcome.UNCHANGED,
    _ImageOutcome.NO_SOURCE: FileMarksImageOutcome.SKIPPED_NO_SOURCE,
    _ImageOutcome.NO_TARGET: FileMarksImageOutcome.SKIPPED_NO_TARGET,
    _ImageOutcome.FAILED: FileMarksImageOutcome.FAILED,
}


_PLACE_TO_REPORT = {
    PlaceResult.WRITTEN: _ImageOutcome.WRITTEN,
    PlaceResult.UNCHANGED: _ImageOutcome.UNCHANGED,
    PlaceResult.KEPT: _ImageOutcome.UNCHANGED,
}


@write_in_thread
def _place_marked_covers(
    paths: ResolvedPaths,
    *,
    thumb_local: Path | None,
    poster_local: Path | None,
    existing: frozenset[Path],
    config: HotSettings,
    file_info: FileInfo,
    content_type: ContentType,
    watermark_dir: Path | None,
    library_root: Path,
    trash_batch: TrashBatch,
) -> list[_ImageReport]:
    """用无水印源图在库外重做 thumb 与 poster 并落库; 一张失败不影响另一张.

    只更新库里已有的图: 目标不在 ``existing`` 里的那张不新建.
    """
    reports: list[_ImageReport] = []
    with LibraryImagePlacer(
        config=config,
        file_info=file_info,
        content_type=content_type,
        watermark_dir=watermark_dir,
        library_root=library_root,
        trash_batch=trash_batch,
        keep=False,
    ) as placer:

        def report(
            label: str, target: Path, source: Path | None, kind: WatermarkTarget, *, crop: bool = False
        ) -> _ImageReport:
            if target not in existing:
                return _ImageReport(outcome=_ImageOutcome.NO_TARGET, note=f"库里没有{label} ({target.name}), 已跳过")
            if source is None:
                return _ImageReport(outcome=_ImageOutcome.NO_SOURCE, note=f"{label}没有可用的无水印源图, 已跳过")
            try:
                result = (
                    placer.place_cropped_poster(source, target) if crop else placer.place(source, target, cover=kind)
                )
            except OSError as exc:
                logger.warning("file marks image failed", target=str(target), error=str(exc))
                return _ImageReport(outcome=_ImageOutcome.FAILED, note=f"{label}写入失败: {exc}")
            if result is PlaceResult.NOT_CROPPABLE:
                return _ImageReport(
                    outcome=_ImageOutcome.NO_SOURCE, note=f"{label}没有源图, 且按设置或内容类型不能从封面裁切, 已跳过"
                )
            if result is PlaceResult.CROP_FAILED:
                return _ImageReport(outcome=_ImageOutcome.FAILED, note=f"{label}从封面裁切失败, 原图保留")
            return _ImageReport(outcome=_PLACE_TO_REPORT[result])

        reports.append(report("缩略图", paths.thumb, thumb_local, WatermarkTarget.THUMB))
        # 海报没有源图时按整理同样的规则从封面裁切.
        if poster_local is not None:
            reports.append(report("海报", paths.poster, poster_local, WatermarkTarget.POSTER))
        else:
            reports.append(report("海报", paths.poster, thumb_local, WatermarkTarget.POSTER, crop=True))
    return reports


@stall.writes  # (fork, Q425) NFO 已经写过: 目标查询超时不能抛出去, 停在只改了一半
async def _update_images(
    metadata: Metadata,
    library: Library,
    paths: ResolvedPaths,
    file_info: FileInfo,
    *,
    config: HotSettings,
    resource_store: ResourceStore,
    web_client: WebClient,
    watermark_dir: Path | None,
    trash_batch: TrashBatch,
) -> tuple[FileMarksImageOutcome, list[str], tuple[FileMarksImageOutcome, FileMarksImageOutcome]]:
    """返回 (汇总桶, 备注, (海报结果, 缩略图结果))."""
    if not config.watermark.enabled:
        off = FileMarksImageOutcome.SKIPPED_WATERMARK_OFF
        return off, ["水印总开关已关闭, 已跳过图片"], (off, off)

    # 源图只取 Resource 里的无水印原图 (本地有就不联网), 与整理的取法一致.
    # 先看目标在不在: 都不在时不取源图, 免得无谓联网; 海报在而封面不在时, 封面仍要取来裁海报.
    existing = frozenset([p for p in (paths.thumb, paths.poster) if await path_exists(p)])
    thumb_urls, poster_urls = metadata.thumb_urls, metadata.poster_urls
    poster_local = None
    policy = size_policy_from_config(config.scraping)  # 与刮削同一套判据: 疑似占位图不取
    # 第一层: 这里补取源图同样要记下载记录, 带上这部片与各网址出自的站 (从库里的各站快照得出)
    with resource_context(
        subject_kind="movie",
        subject_key=metadata.number,
        metadata_id=metadata.id,
        task_id=get_task_id(),
        sites=sites_from_raw(metadata.raw),
    ):
        if paths.poster in existing and poster_urls:
            poster_local = await acquire_first_local(
                poster_urls, resource_store, web_client, kind="poster", size_policy=policy
            )
        needs_thumb = paths.thumb in existing or (paths.poster in existing and poster_local is None)
        thumb_local = (
            await acquire_first_local(thumb_urls, resource_store, web_client, kind="cover", size_policy=policy)
            if needs_thumb and thumb_urls
            else None
        )

    reports = await _place_marked_covers(
        paths,
        thumb_local=thumb_local,
        poster_local=poster_local,
        existing=existing,
        config=config,
        file_info=file_info,
        content_type=metadata.content_type,
        watermark_dir=watermark_dir,
        library_root=Path(library.root_for(paths.poster)),
        trash_batch=trash_batch,
    )
    thumb_report, poster_report = reports  # 顺序见 _place_marked_covers: 缩略图在前, 海报在后
    return (
        summarize_images(reports),
        [report.note for report in reports if report.note is not None],
        (_REPORT_TO_OUTCOME[poster_report.outcome], _REPORT_TO_OUTCOME[thumb_report.outcome]),
    )


async def render_companion_paths(
    repo: Repository,
    metadata: Metadata,
    library: Library,
    video: Path,
    file_info: FileInfo,
    safe_dirs: Sequence[Path] | None,
) -> ResolvedPaths:
    """按整理模板渲染视频旁附属文件的位置 (图片与 NFO 共用); 模板渲染失败抛 ``ValueError``."""
    actor_genders = await repo.get_film_actor_genders(metadata)
    return resolve_companion_paths(
        library, metadata, video, file_info=file_info, safe_dirs=safe_dirs, actor_genders=actor_genders
    )


@owned_by(media_arg())
async def _update_one(
    repo: Repository,
    media: MediaFile,
    *,
    config: HotSettings,
    resource_store: ResourceStore,
    web_client: WebClient,
    safe_dirs: Sequence[Path] | None,
    watermark_dir: Path | None,
    trash_batch: TrashBatch,
) -> FileMarksItem:
    library = await repo.get_library(media.library_id)
    video = await existing_disk_path(Path(media.path))
    if video is None or library is None:
        reason = "视频不存在" if video is None else "所属媒体库不存在"
        return _item(media, False, FileMarksNfoOutcome.FAILED, [], [], FileMarksImageOutcome.FAILED, [reason])

    await refresh_external_subtitle(repo, media, library)
    await refresh_video_info(repo, media, config.video_info)

    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    is_vr = metadata.vr if metadata is not None else False
    # 分辨率按当前 VR 状态现算: 标签手动编辑等路径不会重算存的列.
    definition = await sync_effective_definition(repo, media, is_vr=is_vr)
    # 水印相位与整理同源: 中字取生效值 (判为中文的外挂字幕), 分辨率换成有效值 (实测优先).
    content_type = metadata.content_type if metadata is not None else None
    file_info = media_file_info(
        media.path, has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=content_type
    )
    file_info = replace(file_info, definition=definition)

    linked = normalize_link_template(library.link_template) is not None
    paths: ResolvedPaths | None = None
    path_error: str | None = None
    if metadata is not None and not linked:
        try:
            paths = await render_companion_paths(repo, metadata, library, video, file_info, safe_dirs)
        except ValueError as exc:
            path_error = f"附属文件路径渲染失败: {exc}"

    if linked:
        nfo_outcome, nfo_added, nfo_removed = FileMarksNfoOutcome.SKIPPED_LINK, [], []
        notes = ["库设置了链接模板, NFO 位置不确定, 已跳过 NFO"]
    else:
        # 模板渲染失败 (paths 为 None) 时 NFO 退回视频旁口径; 失败原因只在图片那边记一次.
        nfo = await patch_nfo_file_marks(
            video,
            has_subtitle=media.has_subtitle,
            definition_label=nfo_definition_label(definition, is_vr=is_vr),
            frame_rate_label=frame_rate_label(media.video_frame_rate),
            format3d=effective_format3d(media),
            options=config.nfo,
            nfo_path=paths.nfo if paths is not None else None,
            trailer_pattern=library.trailer_pattern,
            library_root=Path(library.root_for(video)),
        )
        nfo_outcome, nfo_added, nfo_removed = nfo.outcome, nfo.added, nfo.removed
        notes = [nfo.reason] if nfo.reason else []

    # 没有逐张结果的分支, 海报与缩略图都取汇总桶的值.
    per_image: tuple[FileMarksImageOutcome, FileMarksImageOutcome] | None = None
    if metadata is None:
        images, image_notes = FileMarksImageOutcome.SKIPPED_UNBOUND, ["视频未绑定影片条目, 只更新 NFO"]
    elif linked:
        images, image_notes = FileMarksImageOutcome.SKIPPED_LINK, ["库设置了链接模板, 图片位置不确定, 已跳过图片"]
    elif paths is None:
        images, image_notes = FileMarksImageOutcome.FAILED, [path_error or "附属文件路径渲染失败"]
    else:
        try:
            images, image_notes, per_image = await _update_images(
                metadata,
                library,
                paths,
                file_info,
                config=config,
                resource_store=resource_store,
                web_client=web_client,
                watermark_dir=watermark_dir,
                trash_batch=trash_batch,
            )
        except Exception as exc:  # 单个视频的图片失败不能中断整批, 其余视频照常处理
            logger.exception("file marks images failed", media_id=media.id, path=media.path)
            images, image_notes = FileMarksImageOutcome.FAILED, [f"图片更新出错: {exc}"]
    return _item(media, is_vr, nfo_outcome, nfo_added, nfo_removed, images, [*notes, *image_notes], per_image=per_image)


async def auto_marks_ineligible_reason(repo: Repository, media: MediaFile, library: Library) -> str | None:
    """自动更新模式只管「已整理、库里有 NFO」的视频; 不满足返回原因, 满足返回 ``None``.

    刚入库、还没整理的视频走入库模式 (整理时按当时的字幕一并处理), 这里不碰:
    所在库设了整理去向 (源库) 或没绑定影片条目的算还没整理; 设了链接模板的库 NFO 位置不确定, 更新文件标记本来就跳过.
    """
    if library.organize_target_id is not None:
        return "所在库设了整理去向 (源库), 影片尚未整理"
    if media.metadata_id is None:
        return "视频未绑定影片条目, 尚未整理"
    if normalize_link_template(library.link_template) is not None:
        return "库设置了链接模板, NFO 位置不确定"
    metadata = await repo.get_metadata(media.metadata_id)
    video = Path(media.path)
    nfo_path: Path | None = None
    if metadata is not None:
        try:
            file_info = media_file_info(
                media.path, has_subtitle=media.has_subtitle, mosaic=media.mosaic, content_type=metadata.content_type
            )
            nfo_path = (await render_companion_paths(repo, metadata, library, video, file_info, None)).nfo
        except ValueError:
            nfo_path = None  # 渲染失败时退回视频旁的口径, 与 _update_one 一致
    if not await nfo_exists(video, nfo_path=nfo_path, trailer_pattern=library.trailer_pattern):
        return "库里没有这个视频的 NFO"
    return None


async def _best_effort_is_vr(repo: Repository, media: MediaFile) -> bool:
    """出错结果里的立体排布要按 VR 状态算; 取不到 (含数据库出错) 按非 VR."""
    if media.metadata_id is None:
        return False
    try:
        metadata = await repo.get_metadata(media.metadata_id)
    except Exception:  # 只是给出错结果补一个字段, 取不到不能再抛
        return False
    return metadata.vr if metadata is not None else False


async def _update_guarded(
    repo: Repository,
    media: MediaFile,
    *,
    config: HotSettings,
    resource_store: ResourceStore,
    web_client: WebClient,
    safe_dirs: Sequence[Path] | None,
    watermark_dir: Path | None,
    trash_batch: TrashBatch,
) -> FileMarksItem:
    """一个视频整体出错只记在它自己的结果里, 不中断整批; 已回收的旧图仍在共用批次里, 照常返回."""
    is_vr = await _best_effort_is_vr(repo, media)
    try:
        return await _update_one(
            repo,
            media,
            config=config,
            resource_store=resource_store,
            web_client=web_client,
            safe_dirs=safe_dirs,
            watermark_dir=watermark_dir,
            trash_batch=trash_batch,
        )
    except Exception as exc:
        logger.exception("file marks failed", media_id=media.id, path=media.path)
        return _item(
            media, is_vr, FileMarksNfoOutcome.FAILED, [], [], FileMarksImageOutcome.FAILED, [f"更新文件标记出错: {exc}"]
        )


def _item(
    media: MediaFile,
    is_vr: bool,
    nfo: FileMarksNfoOutcome,
    added: list[str],
    removed: list[str],
    images: FileMarksImageOutcome,
    notes: list[str],
    *,
    per_image: tuple[FileMarksImageOutcome, FileMarksImageOutcome] | None = None,
) -> FileMarksItem:
    poster, thumb = per_image if per_image is not None else (images, images)
    return FileMarksItem(
        id=media.id,
        path=media.path,
        has_subtitle=media.has_subtitle,
        definition=media.definition,
        frame_rate=nominal_frame_rate(media.video_frame_rate),
        stereo_format=effective_stereo(media, is_vr=is_vr),
        nfo=nfo,
        nfo_added=added,
        nfo_removed=removed,
        images=images,
        poster=poster,
        thumb=thumb,
        notes=[note for note in notes if note],
    )


async def update_file_marks(
    repo: Repository,
    media_files: Sequence[MediaFile],
    *,
    config: HotSettings,
    resource_store: ResourceStore,
    web_client: WebClient,
    safe_dirs: Sequence[Path] | None,
    watermark_dir: Path | None,
) -> list[FileMarksItem]:
    """逐个视频重新检测字幕与实测视频信息, 再校正 NFO 与 poster / thumb 水印; 调用方负责持有各库的任务锁.

    本次请求共用一个 ``FILE_MARKS`` 回收批次: 被替换的旧图都归入其中, 可在回收站还原.
    """
    trash_batch = TrashBatch.start(TrashBatchKind.FILE_MARKS)
    items = [
        await _update_guarded(
            repo,
            media,
            config=config,
            resource_store=resource_store,
            web_client=web_client,
            safe_dirs=safe_dirs,
            watermark_dir=watermark_dir,
            trash_batch=trash_batch,
        )
        for media in media_files
    ]
    for media, item in zip(media_files, items, strict=True):
        if media.id is None or FileMarksImageOutcome.FAILED is item.images or item.nfo is FileMarksNfoOutcome.FAILED:
            continue
        failures.item_ok(ALERT_GROUP, media.id)
        if media.file_marks_pending:  # (fork, Q556) 做成了才清
            await repo.update_media_file(media.id, file_marks_pending=False)
    return items
