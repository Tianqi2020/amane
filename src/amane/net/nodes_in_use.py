"""(fork) 别的代理软件正在使用哪些 Surfshark 节点. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

同一把密钥同时连接同一个节点会互相打断. 别的软件里手动更换节点时, 设置里填写的 ``skip_nodes`` 随即过时, 因此从 Clash / mihomo
内核的查询接口读取当前选中项. 只发 GET 请求, 不触发对节点的测速.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence

import httpx2 as httpx
import structlog
from pydantic import BaseModel, ValidationError

logger = structlog.get_logger()

_TIMEOUT_S = 2.0
_CODE = re.compile(r"(?<![a-z0-9-])[a-z]{2}-[a-z]{3}(?![a-z0-9-])")
"""节点短名, 如 ``us-bos``. 代理软件里的名称由用户起, 短名可以出现在任何位置."""


_GROUPS = "/proxies/"


class _Group(BaseModel):
    """``GET /proxies/<名称>`` 的回应里用到的部分."""

    now: str = ""


class _Connection(BaseModel):
    chains: list[str] = []
    """依次为实际使用的节点、选中它的各级分组."""


class _Connections(BaseModel):
    """``GET /connections`` 的回应里用到的部分."""

    connections: list[_Connection] | None = None


def node_codes(name: str) -> frozenset[str]:
    """名称里出现的全部节点短名."""
    return frozenset(_CODE.findall(name.lower()))


async def nodes_in_use(urls: Sequence[str], *, lingering: bool = False) -> frozenset[str]:
    """各查询地址当前选中的节点. 读不到 (软件没有运行、地址有误) 时视为没有使用, 不报错.

    ``lingering``: 同时包含更换节点之前建立、尚未结束的连接所用的节点."""
    if not urls:
        return frozenset()
    async with httpx.AsyncClient(timeout=_TIMEOUT_S, trust_env=False) as http:
        reads = [_selected(http, url) for url in urls]
        if lingering:
            reads += [_connected(http, url) for url in urls]
        found = await asyncio.gather(*reads)
    return frozenset().union(*found)


async def _selected(http: httpx.AsyncClient, url: str) -> frozenset[str]:
    group = await _read(http, url, _Group)
    return node_codes(group.now) if group is not None else frozenset()


async def _connected(http: httpx.AsyncClient, url: str) -> frozenset[str]:
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return frozenset()
    root, found, name = parsed.path.rpartition(_GROUPS)
    if not found:
        return frozenset()
    reply = await _read(http, str(parsed.copy_with(path=f"{root}/connections")), _Connections)
    if reply is None or reply.connections is None:
        return frozenset()
    return frozenset().union(*(node_codes(c.chains[0]) for c in reply.connections if name in c.chains))


async def _read[T: BaseModel](http: httpx.AsyncClient, url: str, model: type[T]) -> T | None:
    try:
        reply = await http.get(url)
        reply.raise_for_status()
        return model.model_validate_json(reply.content)
    except (httpx.HTTPError, httpx.InvalidURL, ValidationError) as exc:
        logger.debug("nodes in use unknown", problem=type(exc).__name__)
        return None
