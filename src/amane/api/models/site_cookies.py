"""``/api/config/sites/{site}/cookies`` 的请求与响应. 任何模型都不含 cookie 值."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from ...crawlers.login_probe import LoginState, LoginUnknownReason
from ...net.cookie_import import CookieSkipReason, CookieStatus
from ...net.errors import FailureReason
from ...net.login_window import LoginWindowState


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
    has_login_form: bool = False
    """该站有「登录窗口」(``CrawlerProfile.login_form``): 界面据此显示「登录」按钮."""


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


class CornerWindowOpenResponse(BaseModel):
    """(fork) 「打开验证窗口」的结果."""

    site: str
    passed: bool
    """``True`` = 小窗里过了人机验证, 该站的刮削照常继续 (之前推迟的影片会自动补抓)."""
    code: str | None = None
    """没过时的原因码: ``corner_timeout`` (时限内没过) / ``corner_launch_failed`` (浏览器起不来) / ``corner_profile_busy`` (登录窗口开着)."""


class LoginWindowResponse(BaseModel):
    """站点登录窗口的状态. 不含用户名、密码与 cookie 值."""

    site: str
    state: LoginWindowState
    started_at: float | None = None
    finished_at: float | None = None
    reason: str | None = None
    """失败类别 (固定字符串或异常类名), 如 ``no_display`` / ``form_not_found`` / ``window_closed``."""
    cookie_names: list[str] = []
    """成功时存进设置的 cookie 名."""
