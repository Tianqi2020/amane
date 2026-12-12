"""站点登录态探测: 来源在 ``CrawlerProfile.login_probe`` 声明探测页与两侧标记, 本模块只做判定与取页.

判定看页面正文里是否出现标记串, 已登录标记优先 (未登录标记常是导航里一直存在的登录入口).
结果只含 cookie 名字, 不含值.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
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
    SUSPENDED = "suspended"
    """账号停用中 (恢复时间前不请求): 测试登录不发请求, 结论里带恢复时间."""


#: 站点把账号临时停用时的说明页 (javdb / javlibrary 共用). 中文两种写法取自 2026-12-12 的真实页面 (「帳號已被臨時停用: 系統檢測到該帳號的瀏覽速度遠超正常用戶, 判定為異常採集行為. 將於 2026-12-13 12:02 (UTC+08:00) 自動恢復.」);
#: 简体与英文界面的措辞是按站点惯例推断的, 没有见过真实页面.
SUSPENDED_MARKERS = (
    "帳號已被臨時停用",
    "账号已被临时停用",
    "account has been temporarily suspended",
    "account is temporarily suspended",
)
SUSPENDED_UNTIL_PATTERN = r"(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{1,2}:\d{2}(?::\d{2})?)\s*\(?\s*UTC\s*(?P<tz>[+-]\d{1,2}(?::?\d{2})?)\s*\)?"


@dataclass(frozen=True, slots=True)
class LoginProbe:
    """登录探测声明. 标记都是页面 HTML 里的子串."""

    path: str
    logged_in_markers: tuple[str, ...]
    logged_out_markers: tuple[str, ...]
    suspended_markers: tuple[str, ...] = ()
    """账号被站点临时停用时页面里的标记 (子串, 不区分大小写); 命中就立即熔断该站, 不论页面里有没有登录表单 (见 ``detect_suspension``)."""
    suspended_until_pattern: str | None = None
    """恢复时间的正则, 命名组 ``date`` (YYYY-MM-DD)、``time`` (HH:MM, 可带秒)、``tz`` (如 ``+08:00`` / ``+8``; 缺省按 UTC). 只在命中标记之后的一小段里找; 没声明或没匹配上按 24 小时算."""
    normal_page_markers: tuple[str, ...] = ()
    """正常内容页的标记 (子串, 不区分大小写: 如详情页的复制按钮、搜索页的结果卡片). 页面里有其中任何一个就说明是正常页面, **不判停用**
    (评论 / 简介里出现停用字样不能把整站熔断); 空 = 不做这个排除."""
    login_cookie_names: tuple[str, ...] = ()
    """该站表示「已登录」的 cookie 名: 只配了别的 cookie (cf_clearance / over18 / locale ...) 的站不受登录失效熔断管. 空 = 没声明, 排除常见的非登录 cookie 后其余都算."""


@dataclass(frozen=True, slots=True)
class Suspension:
    marker: str
    until: float | None
    """页面写明的恢复时间 (unix 秒); 没写 / 没解析出为 ``None``."""


_TZ = re.compile(r"^(?P<sign>[+-])(?P<h>\d{1,2})(?::?(?P<m>\d{2}))?$")
_AFTER_MARKER = 400
"""恢复时间只在标记之后这么多个字符里找 (停用说明一般就一句话); 不再兜底搜整页, 免得抓到页面别处的日期."""


def _parse_until(match: re.Match[str]) -> float | None:
    groups = match.groupdict()
    date, clock = groups.get("date"), groups.get("time")
    if not date or not clock:
        return None
    tz: timezone = UTC
    raw = (groups.get("tz") or "").strip()
    if raw:
        parsed = _TZ.match(raw)
        if parsed is None:
            return None
        offset = timedelta(hours=int(parsed["h"]), minutes=int(parsed["m"] or 0))
        tz = timezone(-offset if parsed["sign"] == "-" else offset)
    hour, _, rest = clock.partition(":")
    try:
        stamp = datetime.strptime(f"{date} {int(hour):02d}:{rest[:2]}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    except ValueError:
        return None
    return stamp.astimezone(UTC).timestamp()


def detect_suspension(html: str, probe: LoginProbe) -> Suspension | None:
    """页面是不是「账号被临时停用」说明页: 命中 ``probe.suspended_markers`` 之一 (不区分大小写), 并按 ``suspended_until_pattern`` 解析恢复时间.

    必须先于登录页判定 (``reject_login_page``): 停用页可能同时带登录链接 / 表单, 当成登录失效会白白去重新导入 cookie.
    """
    if not probe.suspended_markers:
        return None
    lowered = html.lower()
    if any(marker.lower() in lowered for marker in probe.normal_page_markers):
        return None  # 页面有正常内容: 停用字样只可能出现在评论 / 简介里
    pattern = re.compile(probe.suspended_until_pattern) if probe.suspended_until_pattern else None
    hit: tuple[int, str, float | None] | None = None
    for marker in probe.suspended_markers:
        index = lowered.find(marker.lower())
        while index >= 0:
            found = pattern.search(html, index, index + _AFTER_MARKER) if pattern is not None else None
            until = _parse_until(found) if found else None
            # 英文标记 (措辞是推断的, 没有见过真实页面) 必须在附近解析出恢复时间才算数; 中文标记取自真实停用页, 缺恢复时间也算.
            if until is not None or not marker.isascii():
                if hit is None or index < hit[0]:
                    hit = (index, marker, until)
                break
            index = lowered.find(marker.lower(), index + 1)
    if hit is None:
        return None
    return Suspension(marker=hit[1], until=hit[2])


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
