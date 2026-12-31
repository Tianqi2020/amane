"""(fork) 按客户端地址放行请求 (HTTP 与 WebSocket): 本机永远放行, 别的地址须落在 ``access.allowed_networks`` 里.

客户端地址取 ``scope["client"]``. 开发模式下前端 dev server (vite) 代理 ``/api`` 时附带 ``X-Forwarded-For``
(``web/vite-lan-access.ts`` 的 ``xfwd``); uvicorn 默认只采信 127.0.0.1 发来的这个头 (``forwarded_allow_ips``),
并取最右边那个不受信任的地址, 即 vite 自己追加的浏览器真实地址. 所以经代理来的请求也按真实地址判定,
别的设备在请求里伪造的 ``X-Forwarded-For`` 不会被采信. 约定见 ``docs/dev/api.md``「允许访问的网段」.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from ..config.access import client_allowed, is_loopback_client, parse_networks
from .host_check import host_allowed

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = structlog.get_logger("amane.access")


def denied_detail(host: str | None) -> str:
    """拒绝时给对方看的说明. 带上判定所用的地址: 经 Docker 或反向代理时它未必是设备自己的地址, 不写出来无从排查."""
    return (
        f"来源地址 {host} 不在允许访问的网段里, 已拒绝. 要放行: 在运行本服务的电脑上用 localhost 打开「设置 › 常规与显示 › 访问」加上它所在的网段"
        "; 没有本机浏览器可用时 (如 Docker), 改数据目录里 config.toml 的 [access] allowed_networks 后重启."
    )


_BAD_HOST = (
    "访问地址里的主机名不在允许名单里, 已拒绝. 用 localhost 或 IP 地址打开; 要用这个名字, 到「设置 › 常规与显示 › 访问」"
    "把它加进允许的主机名."
)


def scope_client_host(scope: Scope) -> str | None:
    client = scope.get("client")
    return client[0] if client else None


def remote_client_host(scope: Scope) -> str | None:
    """不是本机发来的请求返回客户端地址 (写进访问日志); 本机或没有地址返回 None."""
    host = scope_client_host(scope)
    return None if is_loopback_client(host) else host


class ClientAccessMiddleware:
    """纯 ASGI 中间件: ``BaseHTTPMiddleware`` 不经过 WebSocket, 而事件推送走 WebSocket, 同样要拦."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        host = scope_client_host(scope)
        # 每次请求现读热配置, 改设置立即生效
        config = scope["app"].state.runtime.config
        networks = tuple(config.hot.access.allowed_networks)
        if client_allowed(host, parse_networks(networks)):
            # (Q501) 主机名白名单只管接口: 页面本身谁打开都行, 域名指过来的网页调不动接口
            name = Headers(scope=scope).get("host")
            if not scope.get("path", "").startswith("/api/") or host_allowed(name, config):
                await self.app(scope, receive, send)
                return
            logger.warning("request with an unknown host name denied", host=name, path=scope.get("path"))
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await JSONResponse(status_code=403, content={"detail": _BAD_HOST})(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # 访问日志不含 WebSocket, 这里单独记; 握手完成前关闭 = 服务端对升级请求回 HTTP 403
            logger.info("websocket client denied", client=host, path=scope.get("path"))
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse(status_code=403, content={"detail": denied_detail(host)})(scope, receive, send)
