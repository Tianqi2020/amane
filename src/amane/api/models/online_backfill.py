"""(fork) 缺项补问接口的响应模型."""

from pydantic import BaseModel, ConfigDict


class BackfillSite(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    site: str
    remaining: int
    """还没问过它的片数."""
    asked_today: int
    blocked: str | None = None
    """现在不点名它的原因: ``paused`` 站点暂停 / 判故障 / 近期撞验证; ``unavailable`` 账号停用或熔断; ``budget`` 今天的额度用到一半了; ``no_daily_limit`` 这个登录站没有每天上限, 先不补问."""


class BackfillStopped(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    metadata_id: int
    number: str
    reasons: dict[str, str]
    """还没答复的站 → 最近一次失败原因 (没有记录时为空串)."""


class BackfillStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    enabled: bool
    remaining: int
    """还有站没问过的片数 (含停下的)."""
    asked_today: int
    sites: list[BackfillSite]
    stopped: list[BackfillStopped]


class BackfillRetryResponse(BaseModel):
    reset: int
