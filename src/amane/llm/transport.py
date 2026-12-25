"""(fork) 各处大模型客户端共用的传输客户端: 模型服务在本机时直连, 不走代理.

代理软件未必放行发往 127.0.0.1 的请求 (会回 502), 而程序会把它当成模型服务出错. 本机地址同时不读环境变量与系统设置里的代理.
"""

from __future__ import annotations

from httpx2 import AsyncClient, Timeout

from .failures import endpoint_category

__all__ = ["llm_http_client"]

_POOL_NUDGE = 0.001
"""openai / anthropic SDK 把「超时等于传输客户端自带默认值 (``Timeout(5.0)``)」当成没设置, 改用自己的 600 秒.
取用连接的那一项多给一点, 让正好 5 秒的设置仍算设置过; 连接、读、写不变."""


def llm_http_client(base_url: str | None, *, proxy: str | None, timeout: float) -> AsyncClient:
    """``base_url`` 是模型服务地址; 不是本机 (含留空用官方地址) 时走 ``proxy``."""
    local = endpoint_category(base_url).startswith("loopback:")
    return AsyncClient(
        proxy=None if local else proxy,
        trust_env=not local,
        timeout=Timeout(timeout, pool=timeout + _POOL_NUDGE),  # (fork)
        follow_redirects=True,
    )
