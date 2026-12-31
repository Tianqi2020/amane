"""(fork) Surfshark 的服务器列表: 取列表、缓存到本机、挑选节点. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

列表地址是 Surfshark 自家软件使用的接口, 不需要登录, 也没有写进官方文档, 随时可能变更: 格式对不上时抛 ``ServerListError``, 调用方改用缓存.
列表给出节点的域名与公钥, 不含用户的任何凭据.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ..utils.replace import write_via_unique_tmp  # (fork)

if TYPE_CHECKING:
    from .proxy_pool import ExitHealth

logger = structlog.get_logger()

SERVER_LIST_URL = "https://api.surfshark.com/v4/server/clusters/generic"
WIREGUARD_PORT = 51820
LIST_MAX_AGE = timedelta(days=1)
"""缓存在这个时限内直接使用, 不再请求."""
_LIST_TIMEOUT = 20.0
LIST_RETRY_S = 600.0
"""(fork) 有旧缓存时, 下载失败后这么久内直接用旧缓存, 不再每次调用都重下."""


class ServerListError(Exception):
    """取不到列表, 或内容不是预期的格式."""


class SurfsharkNode(BaseModel):
    """列表里的一个节点 (城市). 字段名与接口返回一致."""

    host: str = Field(alias="connectionName", pattern=r"^[a-z0-9.-]+$")
    public_key: str = Field(alias="pubKey", min_length=1)
    country: str
    country_code: str = Field(alias="countryCode")
    city: str = Field(alias="location")
    load: float = 100.0
    tags: list[str] = []

    @property
    def code(self) -> str:
        """节点的短名, 如 ``us-bos``: 域名的第一段."""
        return self.host.partition(".")[0]

    @property
    def virtual(self) -> bool:
        """虚拟位置: IP 登记在该国家, 机器在别处."""
        return "virtual" in self.tags


_NODES = TypeAdapter(list[SurfsharkNode])


def parse_server_list(content: bytes | str) -> list[SurfsharkNode]:
    """解析接口返回的 JSON. 空列表同样视为格式不符."""
    try:
        nodes = _NODES.validate_json(content)
    except ValidationError as exc:
        first = exc.errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "整份内容"
        raise ServerListError(f"Surfshark 服务器列表的格式变了: {where} ({first['type']})") from None
    if not nodes:
        raise ServerListError("Surfshark 服务器列表是空的")
    return nodes


async def download_server_list() -> bytes:
    """请求一次列表接口, 返回原文."""
    try:
        async with AsyncSession() as http:
            reply = await http.get(SERVER_LIST_URL, timeout=_LIST_TIMEOUT)
    except RequestException as exc:
        raise ServerListError(f"取不到 Surfshark 服务器列表: {type(exc).__name__}") from None
    if reply.status_code != 200:
        raise ServerListError(f"取不到 Surfshark 服务器列表: HTTP {reply.status_code}")
    return reply.content


@dataclass(frozen=True, slots=True)
class CachedList:
    nodes: list[SurfsharkNode]
    fetched_at: datetime


def read_cache(path: Path) -> CachedList | None:
    """(同步) 读缓存; 没有或已损坏时返回 ``None``."""
    try:
        nodes = parse_server_list(path.read_bytes())
        fetched_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError, ServerListError:
        return None
    return CachedList(nodes, fetched_at)


def write_cache(path: Path, content: bytes) -> None:
    """(同步) 先写临时文件再替换, 中断时不留下半份."""
    write_via_unique_tmp(path, content)


class NodeCatalog:
    """带缓存的服务器列表. 一个进程共用一份 (``node_catalog``)."""

    def __init__(
        self,
        path: Path,
        download: Callable[[], Awaitable[bytes]] = download_server_list,
        *,
        clock: Callable[[], float] = time.monotonic,  # (fork)
    ) -> None:
        self._clock = clock
        self._failed_at: float | None = None
        self._path = path
        self._download = download
        self._lock = asyncio.Lock()
        self.problem: str | None = None
        """最近一次没有更新成功的原因; 更新成功后清空."""

    async def nodes(self) -> list[SurfsharkNode]:
        """一天内的缓存直接使用, 过期重新取. 取不到或格式变了时沿用旧缓存, 没有缓存才抛 ``ServerListError``."""
        async with self._lock:
            cached = await asyncio.to_thread(read_cache, self._path)
            if cached is not None and datetime.now(UTC) - cached.fetched_at < LIST_MAX_AGE:
                return cached.nodes
            # (fork) Q413: 刚失败过就先用旧缓存; 没有缓存时照旧每次都试
            if cached is not None and self._failed_at is not None and self._clock() - self._failed_at < LIST_RETRY_S:
                return cached.nodes
            try:
                content = await self._download()
                nodes = parse_server_list(content)
            except ServerListError as exc:
                self.problem = str(exc)
                self._failed_at = self._clock()
                if cached is None:
                    raise
                logger.warning("surfshark server list not refreshed", problem=str(exc), kept=cached.fetched_at)
                return cached.nodes
            await asyncio.to_thread(write_cache, self._path, content)
            self.problem = None
            self._failed_at = None
            return nodes

    async def find(self, code: str) -> SurfsharkNode:
        """按短名 (如 ``us-bos``) 找节点. 列表里没有时抛 ``ServerListError``."""
        wanted = code.strip().lower()
        for node in await self.nodes():
            if node.code == wanted:
                return node
        raise ServerListError(f"Surfshark 服务器列表里没有节点 {wanted}")


def node_catalog(health: ExitHealth, data_dir: Path) -> NodeCatalog:
    """本进程共用的列表, 挂在会话级的 ``health`` 上. 缓存在 ``data_dir/surfshark/servers.json``."""
    return health.extra("surfshark_catalog", lambda: NodeCatalog(data_dir / "surfshark" / "servers.json"))


def choose_nodes(
    nodes: Collection[SurfsharkNode],
    count: int,
    *,
    skip: Collection[str] = (),
    skip_countries: Collection[str] = ("JP",),
    prefer: Collection[str] = (),
    faults: Mapping[str, int] | None = None,
) -> list[SurfsharkNode]:
    """挑选 ``count`` 个节点, 不足时有多少给多少.

    - ``skip``: 正被别的程序使用的节点. 同一把密钥同时连接同一个节点会互相打断, 必须排除;
    - ``prefer``: 用户指定的或上次能用的节点, 仍在列表里就先用, 避免每天更换;
    - ``faults``: 各节点最近不好用的次数. 其余节点次数少的在前;
    - 次数相同时按负载从低到高, 排除虚拟位置; 每个国家先取一个, 国家取完后再取同国家的其它城市.
    """
    banned = set(skip)
    usable = {n.code: n for n in nodes if n.code not in banned and n.country_code not in skip_countries}
    chosen = [usable[code] for code in dict.fromkeys(prefer) if code in usable][:count]
    taken = {n.code for n in chosen}
    bad = faults or {}
    rest = sorted(
        (n for n in usable.values() if n.code not in taken and not n.virtual),
        key=lambda n: (bad.get(n.code, 0), n.load, n.code),
    )
    seen: dict[str, int] = {}
    for node in chosen:
        seen[node.country_code] = seen.get(node.country_code, 0) + 1
    ranked: list[tuple[int, int, int, SurfsharkNode]] = []
    for index, node in enumerate(rest):
        nth = seen.get(node.country_code, 0)
        seen[node.country_code] = nth + 1
        ranked.append((bad.get(node.code, 0), nth, index, node))
    ranked.sort(key=lambda item: item[:3])
    return chosen + [node for *_, node in ranked[: count - len(chosen)]]
