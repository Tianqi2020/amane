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
    """DMM 外链图, 不下载; 前端经 ``/resources/proxy`` 显示."""
    actors: list[str]
    status: SeriesWorkStatus
    is_new: bool
    in_source: bool
    """来源 (DMM / r18) 本次仍给出该作品; 否则为已下架或改号."""


class SeriesCatalogDetailResponse(SeriesCatalogItem):
    works: list[SeriesWorkItem]
    """发行日倒序."""


class SeriesGapsResponse(BaseModel):
    """一个本地系列的作品清单. 没有清单时 ``catalog`` 为空, 并在解析失败过时给出原因."""

    catalog: SeriesCatalogDetailResponse | None
    unresolved_reason: str | None


class SeriesSeenRequest(BaseModel):
    catalog_ids: list[int] | None = Field(default=None, min_length=1, description="要标为已看的清单; 不给表示全部")


class SeriesSeenResponse(BaseModel):
    cleared: int
