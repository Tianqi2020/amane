"""``/api/config/sites/{site}/cookies`` 的请求与响应. 任何模型都不含 cookie 值."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from ...crawlers.login_probe import LoginState, LoginUnknownReason
from ...net.cookie_import import CookieSkipReason, CookieStatus
from ...net.errors import FailureReason


class CookieImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    """JSON / Netscape cookies.txt / ``name=value; ...`` 三种格式之一."""
    mode: Literal["replace", "merge"] = "replace"


class CookieItemResponse(BaseModel):
    name: str
    expires: float | None
    """unix 秒; ``None`` = 会话 cookie 或手工填写, 没有过期记录."""
    status: CookieStatus


class CookieSkippedResponse(BaseModel):
    name: str
    domain: str | None
    reason: CookieSkipReason


class CookieImportResponse(BaseModel):
    imported: list[CookieItemResponse]
    skipped: list[CookieSkippedResponse]


class CookieListResponse(BaseModel):
    items: list[CookieItemResponse]


class CookieTestResponse(BaseModel):
    state: LoginState | None
    """``None`` 表示没有结论 (该站不支持测试登录, 或没有可用的 cookie), 见 ``reason``."""
    reason: LoginUnknownReason | None = None
    failure: FailureReason | None = None
    url: str | None = None
    marker: str | None = None
    """判定所据的页面标记."""
    sent_cookies: list[str] = []
    """本次请求带上的 cookie 名."""
