from datetime import datetime

from pydantic import BaseModel, Field

from ...db.models import SeriesWorkStatus


class SeriesCatalogSeries(BaseModel):
    """已关联清单的本地系列实体."""

    id: int
    name: str


class SeriesCatalogCounts(BaseModel):
    owned: int
    """有视频."""
    metadata_only: int
    """只有资料."""
    missing: int
    """没有; 不含来源已无的作品 (它们没法再刮削)."""
    new: int
    """上次刷新后新出现、用户还没标为已看的作品."""
    total: int
    """不含限定版."""
    limited: int
    """FANZA 限定版 (DK / TK 开头、主作品也在清单里) 的部数, 不计入以上各项."""


class SeriesCatalogItem(BaseModel):
    id: int
    dmm_series_id: str
    name: str
    """日文系列名."""
    series: list[SeriesCatalogSeries]
    counts: SeriesCatalogCounts
    refreshed_at: datetime | None
    error: str | None
    """最近一次刷新的错误; 成功则为空."""
    subscribed: bool
    subscribed_at: datetime | None


class UnresolvedSeriesItem(BaseModel):
    """名下有影片、却未找到 DMM 系列 ID 的本地系列."""

    series: SeriesCatalogSeries
    error: str
    checked_at: datetime


class SeriesCatalogListResponse(BaseModel):
    items: list[SeriesCatalogItem]
    """缺口 (没有的部数) 多的在前."""
    unresolved: list[UnresolvedSeriesItem]


class SeriesWorkItem(BaseModel):
    number: str
    content_id: str | None
    title: str | None
    release: str | None
    cover_url: str | None
    """DMM 外链图, 不下载; 浏览器直接加载."""
    actors: list[str]
    status: SeriesWorkStatus
    is_new: bool
    in_source: bool
    limited: bool
    """FANZA 限定版: 不计数、不进「刮削缺的全部」, 前端默认折叠."""
    """来源 (DMM / r18) 本次仍给出该作品; 否则为已下架或改号."""


class SeriesCatalogDetailResponse(SeriesCatalogItem):
    works: list[SeriesWorkItem]
    """发行日倒序."""


class SeriesGapsResponse(BaseModel):
    """一个本地系列的作品清单. 没有清单时 ``catalog`` 为空, 并在解析失败过时给出原因."""

    catalog: SeriesCatalogDetailResponse | None
    unresolved_reason: str | None


class SeriesSeenRequest(BaseModel):
    catalog_ids: list[int] | None = Field(
        default=None, min_length=1, description="要标为已看的清单; 与 work_ids 都不给表示全部"
    )
    work_ids: list[int] | None = Field(default=None, min_length=1, description="要标为已看的作品 id (见新片提醒的 id)")


class SeriesSeenResponse(BaseModel):
    cleared: int


class SeriesSubscriptionRequest(BaseModel):
    catalog_ids: list[int] = Field(min_length=1)
    subscribed: bool


class SeriesSeriesSubscriptionRequest(BaseModel):
    subscribed: bool


class SeriesSubscriptionResponse(BaseModel):
    changed: int
    """订阅状态真正变了的清单数."""
    task_id: int | None = None
    """该系列还没有清单时提交的「查找并订阅」任务."""


class SeriesAlertItem(BaseModel):
    """订阅的系列里新出现、本地还没有的作品."""

    id: int
    """作品 id, 用于标为已读."""
    catalog_id: int
    catalog_name: str
    series: list[SeriesCatalogSeries]
    number: str
    title: str | None
    release: str | None
    cover_url: str | None
    first_seen_at: datetime


class SeriesAlertsResponse(BaseModel):
    items: list[SeriesAlertItem]
    """首次发现时间新→旧."""
    total: int


class SeriesAlertCountResponse(BaseModel):
    unread: int
