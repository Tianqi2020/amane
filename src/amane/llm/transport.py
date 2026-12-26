"""(fork) 各处大模型客户端共用的传输客户端: 模型服务在本机时直连, 不走代理.

代理软件未必放行发往 127.0.0.1 的请求 (会回 502), 而程序会把它当成模型服务出错. 本机地址同时不读环境变量与系统设置里的代理, 请求另外与转码轮流用显卡.
"""

from __future__ import annotations

from httpx2 import AsyncBaseTransport, AsyncClient, AsyncHTTPTransport, Request, Response, Timeout

from .failures import endpoint_category
from .local_turn import local_model_turn

__all__ = ["llm_http_client"]

_POOL_NUDGE = 0.001
"""openai / anthropic SDK 把「超时等于传输客户端自带默认值 (``Timeout(5.0)``)」当成没设置, 改用自己的 600 秒.
取用连接的那一项多给一点, 让正好 5 秒的设置仍算设置过; 连接、读、写不变."""


class _LocalTurnTransport(AsyncBaseTransport):
    """(fork) 发给本机模型服务的请求期间占着显卡的使用权 (``local_turn``).

    等待发生在内层传输之前, 不计入读超时; 非流式请求的生成时间全在 ``handle_async_request`` 里.
    """

    def __init__(self, inner: AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: Request) -> Response:
        async with local_model_turn().using():
            return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def llm_http_client(base_url: str | None, *, proxy: str | None, timeout: float) -> AsyncClient:
    """``base_url`` 是模型服务地址; 不是本机 (含留空用官方地址) 时走 ``proxy``."""
    local = endpoint_category(base_url).startswith("loopback:")
    return AsyncClient(
        proxy=None if local else proxy,
        trust_env=not local,
        timeout=Timeout(timeout, pool=timeout + _POOL_NUDGE),  # (fork)
        follow_redirects=True,
        # (fork) 给了 transport 时客户端的 trust_env 管不到它, 这里另外写明.
        transport=_LocalTurnTransport(AsyncHTTPTransport(trust_env=False)) if local else None,
    )
