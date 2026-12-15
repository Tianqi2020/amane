"""HTTP 录制接线 - ContextVar 与可选 recorder lookup.

WebClient 不依赖 observability; 由 observability.recorder 在导入时
``bind_http_recorder_lookup(get_recorder)`` 注入查找函数.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from curl_cffi.requests import Response


class HttpExchangeRecorder(Protocol):
    def record_http(
        self,
        *,
        method: str,
        url: str,
        status: int | None,
        error: str | None,
        content_type: str | None,
        body: bytes | None,
        elapsed_ms: int | None,
        queue_ms: int | None = None,
        attempts: int | None = None,
        capture_body: bool = True,
        exit: str | None = None,  # (fork) 出口名, 见 ``net/proxy_pool.py``
    ) -> None: ...


_skip_http_body_ctx: ContextVar[bool] = ContextVar("skip_http_body", default=False)
_recorder_lookup: Callable[[], HttpExchangeRecorder | None] | None = None


def set_skip_http_body(skip: bool) -> Token[bool]:
    return _skip_http_body_ctx.set(skip)


def reset_skip_http_body(token: Token[bool]) -> None:
    _skip_http_body_ctx.reset(token)


def skip_http_body() -> bool:
    return _skip_http_body_ctx.get()


@contextmanager
def skip_body_recording() -> Generator[None]:
    """请求期间跳过 body 落盘, 只记 meta (get_bytes / download / solver 响应)."""
    token = set_skip_http_body(True)
    try:
        yield
    finally:
        reset_skip_http_body(token)


def bind_http_recorder_lookup(lookup: Callable[[], HttpExchangeRecorder | None]) -> None:
    """通常为 observability.get_recorder."""
    global _recorder_lookup
    _recorder_lookup = lookup


def get_bound_http_recorder() -> HttpExchangeRecorder | None:
    if _recorder_lookup is None:
        return None
    return _recorder_lookup()


class PageSink(Protocol):
    """文本响应的接收方 (``crawlers.http.PageCapture``): 只拿到元信息与响应体, 看不到请求头与 Cookie."""

    def __call__(
        self,
        *,
        method: str,
        url: str,
        final_url: str | None,
        http_status: int | None,
        content_type: str | None,
        body: bytes,
        rendered: bool,
    ) -> None: ...


_page_sink_ctx: ContextVar[PageSink | None] = ContextVar("page_sink", default=None)


def bind_page_sink(sink: PageSink | None) -> Token[PageSink | None]:
    return _page_sink_ctx.set(sink)


def reset_page_sink(token: Token[PageSink | None]) -> None:
    _page_sink_ctx.reset(token)


def get_page_sink() -> PageSink | None:
    return _page_sink_ctx.get()


def emit_response(method: str, url: str, resp: Response) -> None:
    """把一次文本类应答交给当前 sink; 没有 sink 时什么都不做. 读正文失败只丢这一份, 不影响请求."""
    sink = _page_sink_ctx.get()
    if sink is None:
        return
    try:
        body = bytes(resp.content)
        final_url = str(resp.url) if resp.url else None
        content_type = resp.headers.get("Content-Type") or resp.headers.get("content-type")
        status = resp.status_code
    except Exception:
        return
    sink(
        method=method,
        url=url,
        final_url=final_url,
        http_status=status,
        content_type=content_type,
        body=body,
        rendered=False,
    )
