"""(fork, Q501 / Q505) 界面配对与无人模式的请求 / 响应."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class UiSessionStatus(BaseModel):
    paired: bool
    header_token: str | None = None
    """只给带有效会话 cookie 的同源请求; 写请求放在 ``X-Amane-UI-Token``."""
    session_id: int | None = None
    label: str | None = None
    expires_at: datetime | None = None
    launch_available: bool
    """这台设备能不能点「在本机配对」."""
    required: bool
    """浏览器测试模式下为假: 不提示配对."""


class UiLaunchRequest(BaseModel):
    host_hint: Literal["localhost", "127.0.0.1", "[::1]"] = "localhost"


class UiLaunchResponse(BaseModel):
    opened: bool


class UiPairBody(BaseModel):
    nonce: str = Field(min_length=1, max_length=200)


class UiPairResponse(BaseModel):
    next: str | None
    """配对页接着打开哪里; 前端另外起服务 (开发版) 时为空."""


class UiPairRequestResponse(BaseModel):
    code: str
    expires_in: int


class UiPairClaimResponse(BaseModel):
    pending: bool


class UiApproveRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class UiApproveResponse(BaseModel):
    label: str
    client: str | None


class UiSessionItem(BaseModel):
    id: int
    label: str
    client: str | None
    via: str
    issued_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    current: bool


class UiSessionList(BaseModel):
    items: list[UiSessionItem]


class UiRevokeResponse(BaseModel):
    revoked: int


class UnattendedState(BaseModel):
    active: bool
    enabled_at: datetime | None = None
    expires_at: datetime | None = None
    """开着而没有到期时间 = 一直开."""
    default_hours: int
    excludes: list[str]


class UnattendedEnableRequest(BaseModel):
    duration_hours: int | Literal["forever"] | None = None
    """不写 = 设置里的默认时长."""
