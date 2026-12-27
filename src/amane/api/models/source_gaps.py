"""(fork) 「暂时找不到」接口的模型."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from ...enums import CompletenessItem


class SourceGapSite(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    site: str
    role: str = Field(description="main / rescue / on_demand / archive / other (不在路由里)")
    outcome: str = Field(
        description="has_value / url_dead / url_failed / url_untried / empty_page / not_found / mismatch / "
        "permanent / failed / not_sent / not_asked / not_candidate (这一项不问它)"
    )
    at: datetime | None = None
    first_at: datetime | None = None
    count: int = 0
    how: str | None = Field(default=None, description="direct / browser / mirror / reuse / file / archive")
    exit: str | None = Field(default=None, description="出口名; 直连请求而为空 = 当时没记出口")
    http_status: int | None = None
    reason: str | None = None
    task_id: int | None = None


class SourceGapUrl(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    url: str
    site: str | None
    method: str | None
    outcome: str = Field(description="gone / placeholder / rejected / archive_missing / error / ok / untried")
    state: str
    http_status: int | None = None
    at: datetime | None = None
    count: int = 0
    next_at: datetime | None = None
    exit: str | None = None
    same_exit_ok: bool = False
    final_url: str | None = None
    history_missing: bool = Field(default=False, description="历次下载记录这次没取到, count / next_at 不可信")


class SourceGapResource(BaseModel):
    name: str
    status: str


class SourceGapItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    item: CompletenessItem
    state: str = Field(description="nosource / partial / failed")
    kind: str | None = Field(description="no_url / dead_urls")
    classified_at: datetime | None = None
    auto_retries: int = 0
    max_auto_retries: int
    last_retry_at: datetime | None = None
    last_retry_cause: str | None = None
    next_retry_at: datetime | None = None
    sites: list[SourceGapSite]
    urls: list[SourceGapUrl]
    resources: list[SourceGapResource]
    unasked: list[str]


class SourceGapsResponse(BaseModel):
    items: list[SourceGapItem]


class SourceGapRetryRequest(BaseModel):
    items: list[CompletenessItem] | None = Field(default=None, description="只再试这几项; 不给 = 全部")


class SourceGapRetryResponse(BaseModel):
    items: list[CompletenessItem]
    """排了哪些项."""
    sites: list[str]
    """点名了哪些站."""


class NosourceRetryRequest(BaseModel):
    items: list[CompletenessItem] | None = None
    dry_run: bool = False


class NosourceRetryResponse(BaseModel):
    films: int
    requests: dict[str, int]
    """站 → 估计请求数."""


class NosourceScanResponse(BaseModel):
    task_id: int | None


class NosourceItemCount(BaseModel):
    item: CompletenessItem
    nosource: int
    partial: int


class NosourceSummary(BaseModel):
    items: list[NosourceItemCount]
    waiting: dict[str, int]
    """等着再试的部数, 按起因 (new_source / rule_change / manual_requested)."""
    scanned_at: datetime | None
    """本次启动后最近一次全库盘点的时间."""
