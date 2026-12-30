"""名单来源的取页: 每个主机全局串行、间隔不小于 10 秒 (经 ``crawlers.host_gate.paced``), 直连, 遇到 403 / 429 / 挑战 / 其它请求错误立即停.

不重试、不换出口、不用过盾服务: 停下就把原因交给调用方记 warning, 下次同步再来. 请求一律只发一次 (``max_attempts=1``, 403 / 406 也不换指纹重发 ``rotate_on_block=False``):
网络栈默认对 408 / 503 / 504 / 连接错误退避重试, 间隔达不到 10 秒, 而 Cloudflare 的挑战常是 503, 所以这里全部当失败立即停.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from ..crawlers.host_gate import paced
from ..net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from ..net.exit_errors import ExitsUnavailable
from ..net.proxy_pool import DIRECT_EXIT, ExitRouter, pin_exit
from ..net.remote_json import response_json  # (fork) 远程 JSON 不经 orjson

if TYPE_CHECKING:
    from curl_cffi.requests import Response

    from ..crawlers.http import HttpClient

MIN_INTERVAL = 10.0
"""同一主机相邻两次请求的最小间隔 (秒)."""
_CHALLENGE_MARKERS = ("Just a moment", "cf-browser-verification", "Attention Required")
_BLOCKED_STATUS = frozenset({401, 403, 406, 451})
_REASON_TEXT: dict[str, str] = {
    FailureReason.CLOUDFLARE_CHALLENGE: "被站点挡住 (Cloudflare 验证页)",
    FailureReason.CLOUDFLARE_BLOCKED: "被站点挡住 (Cloudflare 拦截页)",
    FailureReason.IP_BANNED: "被站点挡住 (出口 IP 被封)",
    FailureReason.GEO_RESTRICTED: "被站点挡住 (地区限制)",
    FailureReason.AGE_VERIFICATION: "被站点挡住 (要求年龄验证)",
    FailureReason.LOGIN_REQUIRED: "被站点挡住 (要求登录)",
    FailureReason.RATE_LIMITED: "被站点限流 (请求太频繁)",
    FailureReason.TIMEOUT: "请求超时",
    FailureReason.NETWORK: "连不上站点",
    FailureReason.SERVER_ERROR: "站点服务器出错",
    FailureReason.PARSE_ERROR: "页面认不出 (不是预期的格式, 可能被拦截或改版)",
}


class SyncStopped(Exception):
    """同步被来源挡住 (403 / 429 / 挑战 / 请求错误), 本次不再继续."""

    def __init__(self, url: str, reason: str, status: int | None = None, *, detail: str | None = None) -> None:
        self.url = url
        self.reason = reason
        self.status = status
        self.detail = detail
        super().__init__(f"{reason}: {url}" + (f" ({status})" if status else ""))

    def describe(self) -> str:
        """给用户看的原因 (不含网址)."""
        text = _REASON_TEXT.get(self.reason)
        if self.status in _BLOCKED_STATUS and self.reason in (FailureReason.HTTP_ERROR, None):
            text = "被站点挡住"
        if text is None:
            text = "请求失败" if self.status else f"请求失败 ({self.detail or self.reason})"
        return text + (f" (HTTP {self.status})" if self.status else "")


def _unexpected_kind(exc: SourceError) -> str | None:
    """网络栈兜底的「unexpected: 异常类名: 文字」只取异常类名, 给原因里指个方向 (完整文字在请求日志里)."""
    message = getattr(exc, "message", "")
    if exc.reason is not FailureReason.UNEXPECTED or not message.startswith("unexpected: "):
        return None
    return f"意外错误 {message.removeprefix('unexpected: ').split(':', 1)[0]}"


class PageMissing(Exception):
    """404: 页面不存在 (演员页被删 / 改名)."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(url)


class Fetcher(Protocol):
    requests: int

    async def json(self, url: str) -> Any: ...

    async def text(self, url: str, *, encoding: str) -> str: ...


class HostFetcher:
    """一个主机的取页器; 同一出站通道上同一主机共用一个门 (其它来源如 sougouwiki 与它合计限速)."""

    def __init__(self, client: HttpClient, host: str, *, interval: float = MIN_INTERVAL) -> None:
        self._client = client
        self._host = host
        self._interval = interval
        self.requests = 0

    async def _call(self, url: str, call: Callable[[], Any], *, missing: frozenset[int] = frozenset({404})) -> Any:
        self.requests += 1
        try:
            return await paced(self._client, self._host, self._interval, call)
        except SourceError as exc:
            if exc.http_status in missing or (exc.reason is FailureReason.NOT_FOUND and 404 in missing):
                raise PageMissing(url) from exc
            raise SyncStopped(url, str(exc.reason), exc.http_status, detail=_unexpected_kind(exc)) from exc

    async def _get(self, url: str) -> Response:
        """(fork) 固定走直连: 代理池给这个主机配了几个出口时 (seesaawiki.jp) 也不换出口; 直连的限速与 429 冷却照旧算数."""
        web = getattr(self._client, "web_client", None)
        router = getattr(web, "exit_router", None)
        if not isinstance(router, ExitRouter) or router.plan_for(self._host) is None:
            router = None
        elif (wait := router.health.available_in(DIRECT_EXIT, self._host)) > 0:  # 直连在休息: 不发
            raise ExitsUnavailable(
                url,
                RequestFailure(
                    kind=FailureKind.HTTP_STATUS,
                    status=429,
                    message="exits_cooling",
                    reason=FailureReason.RATE_LIMITED,
                    retry_after=wait,
                ),
            )
        with pin_exit(DIRECT_EXIT):
            try:
                return await self._client.request("GET", url, max_attempts=1, rotate_on_block=False)
            except RequestError as exc:
                if router is not None and exc.http_status == 429:  # 钉住的请求路由不记冷却, 这里记给别的请求看
                    router.health.cool(DIRECT_EXIT, self._host, exc.failure.retry_after if exc.failure else None)
                raise

    async def json(self, url: str) -> Any:
        # WP 的页码越界回 400 (rest_post_invalid_page_number), 当作没有下一页.
        resp: Response = await self._call(url, lambda: self._get(url), missing=frozenset({400, 404}))
        try:
            return response_json(resp)
        except ValueError as exc:
            raise SyncStopped(url, str(FailureReason.PARSE_ERROR)) from exc

    async def text(self, url: str, *, encoding: str) -> str:
        resp: Response = await self._call(url, lambda: self._get(url))
        text = resp.content.decode(encoding, errors="replace")
        if any(marker in text[:4000] for marker in _CHALLENGE_MARKERS):
            raise SyncStopped(url, str(FailureReason.CLOUDFLARE_CHALLENGE))
        return text
