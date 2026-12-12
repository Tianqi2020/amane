"""站点登录态探测: 来源在 ``CrawlerProfile.login_probe`` 声明探测页与两侧标记, 本模块只做判定与取页.

判定看页面正文里是否出现标记串, 已登录标记优先 (未登录标记常是导航里一直存在的登录入口).
结果只含 cookie 名字, 不含值.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog

from ..net.errors import FailureReason, SourceError

if TYPE_CHECKING:
    from .http import HttpClient

logger = structlog.get_logger()


class LoginState(StrEnum):
    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    UNKNOWN = "unknown"


class LoginUnknownReason(StrEnum):
    NETWORK = "network"
    BLOCKED = "blocked"
    NO_MARKER = "no_marker"
    NO_COOKIE = "no_cookie"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class LoginProbe:
    """登录探测声明. 标记都是页面 HTML 里的子串."""

    path: str
    logged_in_markers: tuple[str, ...]
    logged_out_markers: tuple[str, ...]
    login_cookie_names: tuple[str, ...] = ()
    """该站表示「已登录」的 cookie 名: 只配了别的 cookie (cf_clearance / over18 / locale ...) 的站不受登录失效熔断管. 空 = 没声明, 排除常见的非登录 cookie 后其余都算."""


@dataclass(frozen=True, slots=True)
class LoginCheck:
    state: LoginState
    url: str | None = None
    marker: str | None = None
    """判定所据的标记 (命中的那一条)."""
    reason: LoginUnknownReason | None = None
    failure: FailureReason | None = None
    """``reason`` 为 network / blocked 时的底层失败类别."""
    sent_cookies: list[str] = field(default_factory=list)
    """本次请求实际带上的 cookie 名 (已剔除过期项)."""


def detect_login_state(html: str, probe: LoginProbe) -> tuple[LoginState, str | None]:
    for marker in probe.logged_in_markers:
        if marker in html:
            return LoginState.LOGGED_IN, marker
    for marker in probe.logged_out_markers:
        if marker in html:
            return LoginState.LOGGED_OUT, marker
    return LoginState.UNKNOWN, None


async def check_login(
    client: HttpClient, probe: LoginProbe, base_url: str, cookies: dict[str, str], headers: dict[str, str]
) -> LoginCheck:
    """用来源当前的请求栈 (站点代理、浏览器决策、cookie 合并) 取探测页并判定."""
    url = base_url.rstrip("/") + probe.path
    sent = client.cookie_names(url, cookies)
    try:
        html = await client.get_html(url, cookies=cookies, headers=headers)
    except SourceError as exc:
        blocked = exc.reason in {
            FailureReason.CLOUDFLARE_CHALLENGE,
            FailureReason.CLOUDFLARE_BLOCKED,
            FailureReason.IP_BANNED,
            FailureReason.GEO_RESTRICTED,
            FailureReason.AGE_VERIFICATION,
        }
        reason = LoginUnknownReason.BLOCKED if blocked else LoginUnknownReason.NETWORK
        return LoginCheck(LoginState.UNKNOWN, url=url, reason=reason, failure=exc.reason, sent_cookies=sent)
    state, marker = detect_login_state(html, probe)
    if state is LoginState.UNKNOWN:
        return LoginCheck(state, url=url, reason=LoginUnknownReason.NO_MARKER, sent_cookies=sent)
    return LoginCheck(state, url=url, marker=marker, sent_cookies=sent)
