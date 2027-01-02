"""出站失败与来源失败的结构化类型.

WebClient / 爬虫 / 插件 / Recorder 共用这一组类型, 避免 crawlers ↔ observability 互引.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from pydantic import ValidationError

# (fork)
# 浏览器 wait_for 选择器等待超时的消息前缀: 页面已渲染, 换后端结果一样, 浏览器后端据此不切换.
SELECTOR_TIMEOUT = "browser selector timeout"


BROWSER_PAUSED_DETAIL = "browser_paused"
"""``SourceError.detail`` / 失败原因: 来源因连续过盾失败被浏览器池暂停, 这次没发出任何请求 (``BrowserPool`` 的失败暂停, Q229); 与
``cooldown`` / ``queue_timeout`` 同类, 记失败行、恢复后补抓, 但不计入站点健康, 第一层不记尝试."""


class FailureKind(StrEnum):
    """语义在 kind/status, message 仅供展示."""

    HTTP_STATUS = "http_status"
    """status 给出具体码."""
    TIMEOUT = "timeout"
    CURL = "curl"
    UNEXPECTED = "unexpected"


@dataclass(frozen=True, slots=True)
class RequestFailure:
    kind: FailureKind
    message: str
    """日志/展示用, 不承诺可解析语义."""
    status: int | None = None
    """kind=HTTP_STATUS 时必有."""
    body: bytes | None = None
    """截断后的失败响应正文, 拦截判定用."""
    reason: FailureReason | None = None
    """失败语义已知时直接给出, 跳过正文启发式. 浏览器后端用它表达挑战未解决等下游无法从正文判定的失败."""
    # (fork)
    permanent: bool = False
    """重试也不会好的失败 (TLS 证书校验失败、重定向超限、出站策略拒绝); 调用方据此不必按瞬时失败重试."""
    retry_after: float | None = None
    """应答带 ``Retry-After`` 头时换算成的秒数 (整数秒或 HTTP 日期; 缺失 / 无法解析为 ``None``)."""
    solver_unreachable: bool = False
    """(fork) 够不着过盾服务 (连接失败 / 超时 / 网关错). 服务自己回报的过盾超时、目标站错误、没过盾都不算; 角落小窗只在这时转本机."""


class FailureReason(StrEnum):
    """summary.json / task report 的 reason 字段."""

    HTTP_ERROR = "http_error"
    """其余 4xx/5xx; 具体状态码在 http_status."""
    API_ERROR = "api_error"
    """HTTP 状态正常而应答体表示失败 (GraphQL errors 等); 状态码不是失败原因, 因此不写 http_status."""
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    NETWORK = "network"
    CLOUDFLARE_CHALLENGE = "cloudflare_challenge"
    """Just a moment 挑战页."""
    CLOUDFLARE_BLOCKED = "cloudflare_blocked"
    """Ray ID 拦截页, 无挑战."""
    IP_BANNED = "ip_banned"
    GEO_RESTRICTED = "geo_restricted"
    AGE_VERIFICATION = "age_verification"
    LOGIN_REQUIRED = "login_required"
    """站点要求登录而凭据缺失或已失效; 受限页面被重定向到登录页."""
    # (fork)
    ACCOUNT_SUSPENDED = "account_suspended"
    """站点把账号临时停用 (多为请求过快被判为异常采集): 到恢复时间前该站不再请求, 见 ``net.site_session``."""
    EMPTY_RESPONSE = "empty_response"
    NO_USABLE_METADATA = "no_usable_metadata"
    """请求成功但未解析出元数据; 区别于 NOT_FOUND 的 HTTP 404."""
    PARSE_ERROR = "parse_error"
    """响应与读模型不符 (字段缺失/类型变化); 通常意味着站点 schema 已变更."""
    CRAWLER_UNAVAILABLE = "crawler_unavailable"
    """来源实例缺失或构造失败 (配置与插件不再匹配等)."""
    UNEXPECTED = "unexpected"


class SendWithdrawn(Exception):
    """(fork) 写请求发出前的最后一次核对返回假 (用户取消了): 这次没有发."""


UNSENT_MARKS = frozenset({"exits_cooling", "exits_down", "cooldown", "queue_timeout"})
"""(fork) 程序自己拦下、请求没发出的几种 ``SourceError.detail``."""


def attempt_marks(detail: str | None, http_status: int | None) -> tuple[int | None, str | None]:
    """(fork, Q487) 记进第一层 ``fetch_attempts`` 的 (状态码, 备注): 没发出的不记状态码 (``exits_cooling`` 在内存里是 429),
    备注写 ``unsent: <原因>``; 质询页是真应答, 保留状态码并记 ``challenge_page``. 这样能和站点真回的 429 分开."""
    if detail in UNSENT_MARKS:
        return None, f"unsent: {detail}"
    return http_status, detail if detail == "challenge_page" else None


class SourceError(Exception):
    """由 invoke_source 写入站点 outcome, 不视为整任务崩溃."""

    def __init__(
        self,
        reason: FailureReason,
        *,
        http_status: int | None = None,
        detail: str | None = None,
        url: str | None = None,
    ) -> None:
        self.reason = reason
        self.http_status = http_status
        self.detail = detail
        self.url = url
        super().__init__(detail or reason)


class RequestError(SourceError):
    def __init__(self, url: str, failure: RequestFailure | str | None = None) -> None:
        self.url = url
        if isinstance(failure, RequestFailure):
            self.failure = failure
            self.message = failure.message
            reason = classify_request_error(failure)
            http_status = failure.status
        else:
            self.failure = None
            self.message = str(failure) if failure else "request failed"
            reason = FailureReason.NETWORK
            http_status = None
        super().__init__(reason, http_status=http_status, detail=self.message, url=url)
        Exception.__init__(self, f"{url}: {self.message}")


class EgressRejected(RequestError):
    """出站策略拒绝 (协议 / 目标地址不合规).

    与上游故障分开: 调用方据此返回客户端错误, 而不是当作网络故障重试或计入失败缓存.
    ``detail`` 是给调用方直接回给终端用户的口径, 与 ``message`` 的诊断用途分开.
    (fork) ``permanent``: 默认是确定性拒绝; 主机名经 DNS 解析到内网时传 False (见 ``egress.EgressPolicy.ensure_allowed``).
    """

    # (fork)
    def __init__(self, url: str, message: str, *, detail: str = "URL 不受支持", permanent: bool = True) -> None:
        super().__init__(url, RequestFailure(kind=FailureKind.UNEXPECTED, message=message, permanent=permanent))
        self.detail = detail


def parse_detail(exc: ValidationError) -> str:
    """把读模型校验失败压成字段路径 (如 ``data.ppvContent.sample2DMovie``).

    站点响应是外部输入, 只暴露定位所需的位置, 不把 pydantic 全文与内部类名写入 detail.
    """
    paths = [".".join(str(part) for part in error["loc"]) for error in exc.errors()]
    return ", ".join(dict.fromkeys(path for path in paths if path)) or "unknown"


def _status_reason(status: int) -> FailureReason:
    if status == 404:
        return FailureReason.NOT_FOUND
    if status == 429:
        return FailureReason.RATE_LIMITED
    if 500 <= status < 600:
        return FailureReason.SERVER_ERROR
    return FailureReason.HTTP_ERROR


def classify_block(text: str, *, failure: RequestFailure | None = None) -> FailureReason | None:
    """正文启发式优先, 再按状态码分类, 空响应最后."""
    if text:
        reason = _classify_text(text)
        if reason is not None:
            return reason
    if failure is not None and failure.body:
        reason = _classify_text(failure.body.decode("utf-8", errors="replace"))
        if reason is not None:
            return reason
    if failure is not None and failure.status is not None and failure.status >= 400:
        return _status_reason(failure.status)
    if not text:
        return FailureReason.EMPTY_RESPONSE
    return None


_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_HIDDEN = re.compile(r"<(script|noscript|style)\b[^>]*>.*?</\1\s*>", re.DOTALL | re.IGNORECASE)
"""浏览器不当正文显示的块: 脚本、样式, 以及只在禁用脚本时才显示的 noscript (Q106)."""


def _visible_text(text: str) -> str:
    """去掉 HTML 注释与脚本 / 样式 / noscript 块后的文本; 不是 HTML 的原样返回."""
    if "<" not in text:
        return text
    return _HTML_HIDDEN.sub("", _HTML_COMMENT.sub("", text))


_GEO_PHRASES = (
    "not available in your region",
    "お住まいの地域からはご利用になれません",
    # (fork) javdb: 出口所在国家被封时 HTTP 200 回一张英文 + 繁体中文的提示页 (不是挑战页, 换浏览器也一样), 不认出来会被当成「搜不到」
    "access to this site is prohibited in the country where your internet is located",
    "禁止了你的網路所在國家的訪問",
)


_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_OUTAGE_TITLE = re.compile(
    r"^(?:"
    r"(?:ただいま|現在|只今)?\s*(?:システム|サイト|サーバー)?\s*メンテナンス(?:作業)?(?:中|のお知らせ)(?:です)?"
    r"|(?:(?:the\s+)?site\s+|system\s+)?(?:is\s+)?(?:under\s+maintenance|maintenance(?:\s+mode)?)|down\s+for\s+maintenance"
    r"|(?:系统|网站|系統|網站)?(?:维护中|維護中)"
    r"|(?:50[0234]\s*[-:]?\s*)?(?:service\s+(?:temporarily\s+)?unavailable|bad\s+gateway|gateway\s+time-?out"
    r"|internal\s+server\s+error)"
    r")(?:\s*[|｜:：\-–—].{0,40})?$",
    re.IGNORECASE,
)
"""(fork, Q333) 整个标题就是维护 / 出错字样 (后面只许带站名). 作品标题里含这些词不算."""


def _classify_title(text: str) -> FailureReason | None:
    match = _TITLE.search(text)
    if match is None or not _OUTAGE_TITLE.match(match.group(1).strip()):
        return None
    return FailureReason.SERVER_ERROR


def _classify_text(text: str) -> FailureReason | None:
    lower = text.lower()
    # (fork)
    if any(phrase in lower for phrase in _GEO_PHRASES):
        return FailureReason.GEO_RESTRICTED
    if "banned your access" in lower:
        return FailureReason.IP_BANNED
    # 挑战页按平台标记识别, 不依赖页面语言 (本地化标题不含 "just a moment"). ``_cf_chl_opt`` 只在
    # 挑战页出现: ``challenge-platform`` 亦是正常页面的 JS Detection 脚本, 不能单独作为判据.
    # 挑战页同样带 ray-id, 因此必须先于封禁页判定.
    if "_cf_chl_opt" in lower:
        return FailureReason.CLOUDFLARE_CHALLENGE
    if "just a moment" in lower and "cloudflare" in lower:
        return FailureReason.CLOUDFLARE_CHALLENGE
    if "ray-id" in lower and "cf-" in lower:
        return FailureReason.CLOUDFLARE_BLOCKED
    if "driver-verify" in lower:
        return FailureReason.AGE_VERIFICATION
    # (fork)
    # 正常页面也会在 HTML 注释、脚本、noscript 里写「年齢認証」(GloryQuest、WAAP 的 ``<!--年齢認証JS-->``,
    # 年龄确认弹窗的脚本), 只看浏览器显示的正文 (Q106).
    if reason := _classify_title(text):  # (fork, Q333) 维护页 / 服务器出错页: 暂时失败, 不当「站内没有」
        return reason
    visible = _visible_text(text)
    if "年齢認証" in visible or "age verification" in visible.lower():
        return FailureReason.AGE_VERIFICATION
    return None


def classify_request_error(failure: RequestFailure | None) -> FailureReason:
    """无正文信号时按 kind/status 分类."""
    if failure is None:
        return FailureReason.NETWORK
    if failure.reason is not None:
        return failure.reason
    if failure.body:
        reason = _classify_text(failure.body.decode("utf-8", errors="replace"))
        if reason is not None:
            return reason
    if failure.kind == FailureKind.TIMEOUT:
        return FailureReason.TIMEOUT
    if failure.kind == FailureKind.CURL:
        return FailureReason.NETWORK
    if failure.kind == FailureKind.UNEXPECTED:
        return FailureReason.UNEXPECTED
    if failure.status is not None and failure.status >= 400:
        return _status_reason(failure.status)
    return FailureReason.HTTP_ERROR
