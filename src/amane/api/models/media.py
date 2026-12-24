from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from ...db import MediaFile, MediaFileStatus
from ...handlers.file_marks import FileMarksItem
from ...handlers.nfo_rating import NfoRatingItem
from ...media.nfo_backup import NfoVersion
from ...parsing import (
    ContentType,
    Mosaic,
    MosaicNature,
    StereoFormat,
    VideoSize,
    effective_stereo_format,
    mosaic_nature,
    shows_uncensored,
)
from ...utils.model import create_partial_model, to_resp


class MediaFileResponse(BaseModel):
    id: int
    library_id: int
    path: str
    oshash: str | None = None
    size: int | None = None
    duration: float | None = None
    codec: str | None = None
    number: str | None = None
    status: MediaFileStatus
    mosaic: Mosaic | None = None
    censored: bool = False
    uncensored: bool = False
    has_subtitle: bool = Field(
        default=False,
        description="中字生效值: 已判定取 chinese_subtitle, 否则取 has_external_subtitle; 文件名里的标记不算",
    )
    has_external_subtitle: bool = Field(default=False, description="同目录有关联字幕文件 (第一层事实, 不看语言)")
    chinese_subtitle: bool | None = Field(default=None, description="关联字幕正文是否判为中文; 空为还没判定")
    subtitle_judgement: dict[str, Any] | None = Field(
        default=None,
        description="判定记录: 规则版本、时间、每份字幕的编码、汉字 / 假名 / 特有字比例与中文行占比、汇总结论",
    )
    definition: str | None = None
    video_width: int | None = Field(default=None, description="实测画面宽度 (像素), 读不出为空")
    video_height: int | None = Field(default=None, description="实测画面高度 (像素), 读不出为空")
    video_frame_rate: float | None = Field(default=None, description="实测帧率 (fps, 容器原值), 读不出为空")
    stereo_format: StereoFormat | None = Field(
        default=None, description="有效立体排布: 手动值优先, 否则 VR 条目按宽高比猜测; 空为无 / 未知"
    )
    stereo_format_manual: bool = Field(default=False, description="立体排布是否为手动设定")
    metadata_id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def to_media_file_response(
    media: MediaFile, content_type: ContentType | None = None, *, is_vr: bool = False
) -> MediaFileResponse:
    """``censored`` / ``uncensored`` 是这一份文件的马赛克性质, 与 ``mosaic`` 及条目类型合成.

    ``censored`` 只看性质 (带无码标记的副本不算有码), ``uncensored`` 与列表的 ``uncensored`` 筛选同口径:
    条目类型为无码, 或这一份带无码标记. ``content_type`` 为 None (未绑定条目) 时只看自身标记.
    ``is_vr`` 取自所属条目 (未绑定为假), 用于推导有效立体排布.
    """
    response = to_resp(MediaFileResponse, media)
    size = (
        VideoSize(width=media.video_width, height=media.video_height)
        if media.video_width is not None and media.video_height is not None
        else None
    )
    return response.model_copy(
        update={
            "censored": mosaic_nature(media.mosaic, content_type) is MosaicNature.CENSORED,
            "uncensored": shows_uncensored(media.mosaic, content_type),
            "stereo_format": effective_stereo_format(media.stereo_format, size, is_vr),
            "stereo_format_manual": media.stereo_format is not None,
        }
    )


class MediaListResponse(BaseModel):
    items: list[MediaFileResponse]
    total: int


class MediaBatchDeleteRequest(BaseModel):
    """批量删除媒体文件记录; 不存在的 id 计入 missing."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="MediaFile ID 列表; 上限防 SQLite 绑定变量超限")


class MediaBatchDeleteResponse(BaseModel):
    deleted: int = Field(description="成功删除的数量")
    missing: int = Field(description="不存在的 id 数量")


class MediaBatchRestoreNfoRequest(BaseModel):
    """把勾选视频旁的 .nfo.bak 改回 NFO; 不改数据库."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="MediaFile ID 列表; 上限防 SQLite 绑定变量超限")
    version: NfoVersion = Field(default=NfoVersion.PREVIOUS, description="(fork) 还原到上一版还是最早那份")


class NfoBackupDates(BaseModel):
    """(fork) 一个还原选项涉及的文件数, 与那些备份写出的时间范围."""

    files: int = 0
    earliest: datetime | None = None
    latest: datetime | None = None


class MediaBatchNfoBackupsResponse(BaseModel):
    previous: NfoBackupDates
    original: NfoBackupDates


class MediaBatchRestoreNfoResponse(BaseModel):
    restored: list[int] = Field(description="已还原的 MediaFile ID")
    no_backup: list[int] = Field(description="视频旁没有备份")
    ambiguous: list[int] = Field(description="没有同名备份且其它备份不止一个, 未还原")
    failed: list[int] = Field(description="改名失败")
    missing: list[int] = Field(description="不存在的 id")
    held: list[int] = Field(default_factory=list, description="番号暂停处理而跳过的 MediaFile ID")


class MediaBatchUpdateFileMarksRequest(BaseModel):
    """重新检测勾选视频的字幕、分辨率等文件相位, 就地更新 NFO 的文件相关标签与 poster / thumb 角标水印."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="MediaFile ID 列表; 上限防 SQLite 绑定变量超限")


class FileMarksNfoCounts(BaseModel):
    """各 NFO 结果的视频数."""

    changed: int = 0
    unchanged: int = 0
    no_nfo: int = 0
    ambiguous: int = 0
    skipped_link: int = 0
    failed: int = 0


class FileMarksImageCounts(BaseModel):
    """各图片结果的视频数."""

    updated: int = 0
    unchanged: int = 0
    skipped_no_source: int = 0
    skipped_no_target: int = 0
    skipped_watermark_off: int = 0
    skipped_link: int = 0
    skipped_unbound: int = 0
    failed: int = 0


class MediaBatchUpdateFileMarksResponse(BaseModel):
    results: list[FileMarksItem] = Field(description="每个存在的视频一项, 按请求顺序")
    nfo_counts: FileMarksNfoCounts
    image_counts: FileMarksImageCounts
    missing: list[int] = Field(description="不存在的 id")
    held: list[int] = Field(default_factory=list, description="番号暂停处理而跳过的 MediaFile ID")


class MediaBatchUpdateNfoRatingRequest(BaseModel):
    """把勾选视频 NFO 的 ``<rating>`` 就地校正为所属条目的生效分 (个人评分优先, 其次综合评分)."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="MediaFile ID 列表; 上限防 SQLite 绑定变量超限")


class NfoRatingCounts(BaseModel):
    """各结果的视频数."""

    changed: int = 0
    unchanged: int = 0
    no_nfo: int = 0
    ambiguous: int = 0
    skipped_link: int = 0
    skipped_unbound: int = 0
    skipped_no_rating: int = 0
    failed: int = 0


class MediaBatchUpdateNfoRatingResponse(BaseModel):
    results: list[NfoRatingItem] = Field(description="每个存在的视频一项, 按请求顺序")
    counts: NfoRatingCounts
    missing: list[int] = Field(description="不存在的 id")
    held: list[int] = Field(default_factory=list, description="番号暂停处理而跳过的 MediaFile ID")


class MediaBatchStereoFormatRequest(BaseModel):
    """批量设定手动立体排布; ``stereo_format`` 为空表示清除手动值 (恢复自动推导)."""

    ids: list[int] = Field(min_length=1, max_length=1000, description="MediaFile ID 列表; 上限防 SQLite 绑定变量超限")
    stereo_format: StereoFormat | None = Field(description="手动值; NONE 为明确设为非立体, 空为清除")


class MediaBatchStereoFormatResponse(BaseModel):
    updated: list[int] = Field(description="已更新的 MediaFile ID")
    missing: list[int] = Field(description="不存在的 id")


if TYPE_CHECKING:
    type MediaFileUpdateRequest = MediaFile

MediaFileUpdateRequest = create_partial_model(
    MediaFile,
    fields=("status", "number", "path", "metadata_id", "stereo_format"),
    partial_cls_name="MediaFileUpdateRequest",
)
