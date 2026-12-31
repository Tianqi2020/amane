from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from ...db.models import SeriesFolderResolution, SeriesFolderReviewStatus


class SourceSeriesInfo(BaseModel):
    """一个来源 (站点或 local_nfo) 的原始数据里与系列校验有关的字段."""

    series: str | None
    studio: str | None
    publisher: str | None
    title: str | None


class SeriesFolderReviewItem(BaseModel):
    id: int
    media_file_id: int
    metadata_id: int
    number: str
    title: str | None
    path: str
    folder_name: str
    series: str | None
    studio: str | None
    publisher: str | None
    """series / studio / publisher 是拦下时的快照."""
    status: SeriesFolderReviewStatus
    resolution: SeriesFolderResolution | None
    approved_series: str | None
    sources: dict[str, SourceSeriesInfo]
    """各来源的值, 按 ``metadata.raw`` 现算, 按站点名."""
    updated_at: datetime


class SeriesFolderReviewListResponse(BaseModel):
    items: list[SeriesFolderReviewItem]
    total: int


class SeriesFolderAction(StrEnum):
    KEEP_FOLDER = "keep_folder"
    """系列写为文件夹名 (手动写入, 字段随之锁定)."""
    ACCEPT_NEW = "accept_new"
    """接受当前系列, 视频会被移到新系列文件夹."""
    RECHECK = "recheck"
    """换源后按当前元数据重新校验."""


class SeriesFolderResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    action: SeriesFolderAction
    expected: str | None = None
    """``accept_new`` 时确认框里显示的名字; 与当前不一致则 409."""


class SeriesFolderResolveResponse(BaseModel):
    review: SeriesFolderReviewItem
    organize_task_ids: list[int]
    """放行后为该文件入队的整理任务; 所在库没开自动整理时为空, 见 ``organize_manual``."""
    organize_manual: bool = False
    """所在库没开自动整理: 没有排整理, 要整理请用户自己发起 (Q130, 整理只由用户发起)."""


class SeriesFolderMismatchResponse(BaseModel):
    """409 的响应体: 原因与刷新后的待确认项."""

    detail: str
    review: SeriesFolderReviewItem
