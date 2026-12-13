"""名单来源的取页: 每个主机全局串行、间隔不小于 10 秒 (经 ``crawlers.host_gate.paced``), 直连, 遇到 403 / 429 / 挑战 / 其它请求错误立即停.

不重试、不换出口、不用过盾服务: 停下就把原因交给调用方记 warning, 下次同步再来. 请求一律只发一次 (``max_attempts=1``, 403 / 406 也不换指纹重发 ``rotate_on_block=False``):
网络栈默认对 408 / 503 / 504 / 连接错误退避重试, 间隔达不到 10 秒, 而 Cloudflare 的挑战常是 503, 所以这里全部当失败立即停.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from ..crawlers.host_gate import paced
from ..net.errors import FailureReason, SourceError

if TYPE_CHECKING:
    from curl_cffi.requests import Response

    from ..crawlers.http import HttpClient

MIN_INTERVAL = 10.0
"""同一主机相邻两次请求的最小间隔 (秒)."""
_CHALLENGE_MARKERS = ("Just a moment", "cf-browser-verification", "Attention Required")


class SyncStopped(Exception):
    """同步被来源挡住 (403 / 429 / 挑战 / 请求错误), 本次不再继续."""

    def __init__(self, url: str, reason: str, status: int | None = None) -> None:
        self.url = url
        self.reason = reason
        self.status = status
        super().__init__(f"{reason}: {url}" + (f" ({status})" if status else ""))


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
            raise SyncStopped(url, str(exc.reason), exc.http_status) from exc

    async def _get(self, url: str) -> Response:
        return await self._client.request("GET", url, max_attempts=1, rotate_on_block=False)

    async def json(self, url: str) -> Any:
        # WP 的页码越界回 400 (rest_post_invalid_page_number), 当作没有下一页.
        resp: Response = await self._call(url, lambda: self._get(url), missing=frozenset({400, 404}))
        try:
            return resp.json()
        except ValueError as exc:
            raise SyncStopped(url, f"JSON 解析失败: {exc}") from exc

    async def text(self, url: str, *, encoding: str) -> str:
        resp: Response = await self._call(url, lambda: self._get(url))
        text = resp.content.decode(encoding, errors="replace")
        if any(marker in text[:4000] for marker in _CHALLENGE_MARKERS):
            raise SyncStopped(url, str(FailureReason.CLOUDFLARE_CHALLENGE))
        return text
