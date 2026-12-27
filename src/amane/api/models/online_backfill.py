"""(fork) 缺项补问接口的响应模型."""

from pydantic import BaseModel, ConfigDict, Field

from .source_gaps import NosourceSummary


class BackfillSite(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    site: str
    remaining: int
    """还没问过它的片数."""
    asked_today: int
    blocked: str | None = None
    """现在不点名它的原因: ``paused`` 站点暂停 / 判故障 / 近期撞验证; ``unavailable`` 账号停用或熔断; ``budget`` 补问的份额用完了."""


class BackfillStopped(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    metadata_id: int
    number: str
    reasons: dict[str, str]
    """还没答复的站 → 最近一次失败原因 (没有记录时为空串)."""


class BackfillStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    enabled: bool
    """设置里的自动补问是否开着."""
    running: bool
    """人发起的那一次是否在进行."""
    daily_share: int | None
    """发起时填的每天份额; 没填为 ``None``."""
    remaining: int
    """还有站没问过的片数 (含停下的)."""
    asked_today: int
    sites: list[BackfillSite]
    stopped: list[BackfillStopped]
    nosource: NosourceSummary | None = None
    """「暂时找不到」的数字."""


class BackfillRetryResponse(BaseModel):
    reset: int


class BackfillStartRequest(BaseModel):
    daily_share: int | None = Field(default=None, ge=1)
    """没设每天上限的登录站, 这次补问每天最多发几次; 不填就不另设份额."""


class BackfillRunResponse(BaseModel):
    running: bool
    daily_share: int | None
