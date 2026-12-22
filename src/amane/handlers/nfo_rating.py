"""按新评分更新 NFO: 个人评分或综合评分变化后, 就地把 NFO 的 ``<rating>`` 校正为条目当前的生效分.

只改 ``<rating>`` 一个元素 (没有则插入), 不联网, 不改 Metadata、文件名与图片. NFO 的定位与文件标记一致
(``file_marks.render_companion_paths``): 设了链接模板的库跳过, 模板渲染失败时退回视频旁口径.
"""

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import structlog
from pydantic import BaseModel, Field

from ..config import HotSettings
from ..db.models import MediaFile
from ..db.repository import Repository
from ..library.outputs import media_arg, output_owner, owned_by
from ..media.nfo import basis_field_hashes
from ..media.nfo_marks import NfoRatingOutcome, patch_nfo_rating
from ..organize import ResolvedPaths, normalize_link_template
from ..parsing import parse_file_info
from ..utils.threads import existing_disk_path
from .file_marks import render_companion_paths

logger = structlog.get_logger()


class NfoRatingItem(BaseModel):
    """一个视频的处理结果."""

    id: int | None
    path: str
    nfo: NfoRatingOutcome
    rating: float | None = Field(description="条目的生效分, 没有条目或没有评分时为空")
    old: str | None = Field(default=None, description="更新前 NFO 里 <rating> 的文本, 原先没有该元素时为空")
    notes: list[str] = Field(default_factory=list, description="失败或跳过的原因")


def _item(
    media: MediaFile,
    outcome: NfoRatingOutcome,
    rating: float | None,
    *,
    old: str | None = None,
    note: str | None = None,
) -> NfoRatingItem:
    return NfoRatingItem(
        id=media.id, path=media.path, nfo=outcome, rating=rating, old=old, notes=[note] if note else []
    )


@owned_by(media_arg())
async def _update_one(
    repo: Repository, media: MediaFile, *, config: HotSettings, safe_dirs: Sequence[Path] | None
) -> NfoRatingItem:
    library = await repo.get_library(media.library_id)
    video = await existing_disk_path(Path(media.path))
    if video is None or library is None:
        reason = "视频不存在" if video is None else "所属媒体库不存在"
        return _item(media, NfoRatingOutcome.FAILED, None, note=reason)

    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    if metadata is None:
        return _item(media, NfoRatingOutcome.SKIPPED_UNBOUND, None, note="视频未绑定影片条目, 已跳过")
    rating = metadata.score
    if rating is None:
        return _item(media, NfoRatingOutcome.SKIPPED_NO_RATING, None, note="条目没有评分, 不改动 NFO")
    if normalize_link_template(library.link_template) is not None:
        return _item(media, NfoRatingOutcome.SKIPPED_LINK, rating, note="库设置了链接模板, NFO 位置不确定, 已跳过")

    # 渲染失败时 NFO 退回视频旁口径, 与更新文件标记一致.
    paths: ResolvedPaths | None = None
    path_error: str | None = None
    file_info = replace(parse_file_info(media.path, has_subtitle=media.has_subtitle), definition=media.definition)
    try:
        paths = await render_companion_paths(repo, metadata, library, video, file_info, safe_dirs)
    except ValueError as exc:
        path_error = f"附属文件路径渲染失败, 按视频旁口径查找 NFO: {exc}"

    # 就地补丁只改 <rating>: 成果清单里这份 NFO 的依据继承原来的, 只把评分字段更新为当前值 (标 partial).
    with output_owner(basis_patch={"score": (None, basis_field_hashes(metadata)["score"])}):
        result = await patch_nfo_rating(
            video,
            rating=rating,
            options=config.nfo,
            nfo_path=paths.nfo if paths is not None else None,
            trailer_pattern=library.trailer_pattern,
            library_root=Path(library.root_for(video)),
        )
    notes = [note for note in (path_error, result.reason) if note]
    return NfoRatingItem(id=media.id, path=media.path, nfo=result.outcome, rating=rating, old=result.old, notes=notes)


async def _update_guarded(
    repo: Repository, media: MediaFile, *, config: HotSettings, safe_dirs: Sequence[Path] | None
) -> NfoRatingItem:
    """一个视频整体出错只记在它自己的结果里, 不中断整批."""
    try:
        return await _update_one(repo, media, config=config, safe_dirs=safe_dirs)
    except Exception as exc:
        logger.exception("nfo rating failed", media_id=media.id, path=media.path)
        return _item(media, NfoRatingOutcome.FAILED, None, note=f"更新 NFO 评分出错: {exc}")


async def update_nfo_rating(
    repo: Repository, media_files: Sequence[MediaFile], *, config: HotSettings, safe_dirs: Sequence[Path] | None
) -> list[NfoRatingItem]:
    """逐个视频把 NFO 的 ``<rating>`` 校正为所属条目的生效分; 调用方负责持有各库的任务锁."""
    return [
        await _update_guarded(repo, media, config=config, safe_dirs=safe_dirs)
        for media in media_files
        if not await repo.held_media_ids([media.id])  # (fork) 暂停处理的不改、不出现在结果里
    ]
