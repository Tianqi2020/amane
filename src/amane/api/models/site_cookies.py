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
    suspended_until: float | None = None
    """该站账号正被站点临时停用到这个时间 (unix 秒): 导入的 cookie 已保存, 但**不会**解除停用, 到期前该站照常不请求."""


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
    suspended_until: float | None = None
    """``reason`` 为 ``suspended`` 时的恢复时间 (unix 秒); 停用期间测试登录不发请求, 也不会解除停用."""


class LoginCircuitResponse(BaseModel):
    """站点登录失效熔断的状态. 熔断只针对配了 cookie 的站点."""

    site: str
    open: bool
    """``True`` = 登录已判定失效, 该站刮削被直接跳过 (outcome ``login_required`` / ``circuit_open``)."""
    detail: str | None = None
    """触发原因的类别: ``logged_out`` (页面显示未登录) / ``login_required`` (来源报要求登录) / ``account_suspended`` (账号被站点临时停用); 固定文案, 不带来源给的文本."""
    since: float | None = None
    """触发时间 (unix 秒)."""
    suspended_until: float | None = None
    """账号停用的恢复时间 (unix 秒); 到期后第一次请求作探测, 取回正常页面才恢复. 停用期间重新导入 Cookie 无效, 手动重试要 ``force``."""
