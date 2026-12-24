"""(fork) 代理池与本机代理专用的错误类型与判定. 单独成文件: ``http.py`` 与 ``proxy_pool.py`` 互相引用, 放哪边都会循环导入."""

from __future__ import annotations

from typing import TYPE_CHECKING

from curl_cffi.const import CurlECode

from .errors import RequestError

if TYPE_CHECKING:
    from curl_cffi import CurlError

PROXY_DOWN = "proxy_down"
"""失败消息的开头: 代理程序没开着, 连接在本机就被拒绝, 请求没有发到站点 (``handlers/actor_first_fetch.py`` 据此不计重试次数)."""

_PROXY_UNREACHED_CODES = frozenset({CurlECode.COULDNT_RESOLVE_PROXY, CurlECode.COULDNT_CONNECT})
"""经代理时 libcurl 只连代理, 这两个码都是连不上代理. 代理握手失败 (97) 不算: SOCKS5 连不上目标站也报它, 请求已经交给代理."""


class ExitsUnavailable(RequestError):
    """池里的出口全部冷却 (``exits_cooling``) 或不可达 (``exits_down``), 一个请求也没发出. ``WebClient._send`` 原样抛给上层, 不重试."""


def curl_failure_message(error: CurlError, *, proxied: bool) -> str:
    """curl 错误的失败消息; 连不上代理的以 ``PROXY_DOWN`` 开头."""
    return f"{PROXY_DOWN if proxied and error.code in _PROXY_UNREACHED_CODES else 'curl error'}: {error}"


def proxy_was_down(detail: str | None) -> bool:
    return detail is not None and detail.split(":", 1)[0] == PROXY_DOWN
