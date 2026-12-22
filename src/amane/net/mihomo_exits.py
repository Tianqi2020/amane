"""(fork) 一个 mihomo 同时连接多个 WireGuard 节点, 每个节点对应本机一个代理端口.

进程的启动、残留清理、节点域名解析与报错脱敏复用 ``mihomo_line``. 与它的差别:

- 每个监听端口用 ``proxy`` 字段固定到一个节点; 其余流量一律拒绝, 节点不通时不会改从本机直接发出;
- 目标网站的域名经隧道解析 (``remote-dns-resolve``): 本机 DNS 可能给出假地址;
- 部分节点不通不影响其余节点, 不通的记在 ``MihomoExits.failed``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from .mihomo_line import (
    LineError,
    MihomoLine,
    WireGuardNode,
    fetch_through,
    free_port,
    node_addresses,
    parse_wireguard,
    start_mihomo,
)

logger = structlog.get_logger()

_READY_S = 15.0
"""一个节点等待接通的时限."""
_REMOTE_DNS = ("1.1.1.1", "8.8.8.8")


@dataclass(frozen=True, slots=True)
class ExitNode:
    """要连接的节点. ``name`` 在一次启动里不重复."""

    name: str
    host: str = field(repr=False)
    public_key: str = field(repr=False)
    port: int


@dataclass(frozen=True, slots=True)
class _Resolved:
    node: ExitNode
    server: str = field(repr=False)
    listen: int


def exits_config(identity: WireGuardNode, resolved: Sequence[_Resolved]) -> str:
    """mihomo 的配置 (JSON 也是合法的 YAML). ``identity`` 只取用户自己的密钥、隧道地址与 MTU."""
    proxies: list[dict[str, object]] = [
        {
            "name": item.node.name,
            "type": "wireguard",
            "server": item.server,
            "port": item.node.port,
            "ip": identity.address,
            "allowed-ips": ["0.0.0.0/0"],
            "private-key": identity.private_key,
            "public-key": item.node.public_key,
            "mtu": identity.mtu,
            "udp": True,
            "remote-dns-resolve": True,
            "dns": list(_REMOTE_DNS),
            "ip-stack": {"mode": "mips", "congestion-controller": "bbr3"},
        }
        for item in resolved
    ]
    return json.dumps(
        {
            "allow-lan": False,
            "mode": "rule",
            "log-level": "error",
            "ipv6": False,
            "dns": {"enable": True, "nameserver": ["system"]},
            "listeners": [
                {
                    "name": f"in-{item.node.name}",
                    "type": "mixed",
                    "listen": "127.0.0.1",
                    "port": item.listen,
                    "proxy": item.node.name,
                }
                for item in resolved
            ],
            "proxies": proxies,
            "rules": ["MATCH,REJECT"],
        }
    )


@dataclass(slots=True)
class MihomoExits:
    """正在运行的出口. ``urls``: 节点名 -> 本机代理地址; ``failed``: 节点名 -> 不通的原因 (不含地址与密钥)."""

    process: MihomoLine | None
    urls: dict[str, str]
    failed: dict[str, str]

    @property
    def alive(self) -> bool:
        return self.process is not None and self.process.alive


async def _wait_ready(
    line: MihomoLine,
    url: str,
    port: int,
    probe_url: str,
    timeout: float,
    probe: Callable[[str, str, float], Awaitable[str | None]],
) -> str | None:
    """等到该端口能访问 ``probe_url``; 返回不通的原因, 通了为空."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout
    problem: str | None = "端口没有打开"
    while line.alive and (left := deadline - clock()) > 0:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.1)
            continue
        writer.close()
        problem = await probe(url, probe_url, left)
        if problem is None:
            return None
        await asyncio.sleep(0.2)
    return problem if line.alive else f"mihomo 已退出: {line.said()}"


def read_identity(key_file: Path) -> WireGuardNode:
    """(同步) 从用户任一节点的 WireGuard 配置文件读取账号的密钥与隧道地址."""
    try:
        return parse_wireguard(key_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError) as exc:
        raise LineError(f"读不出 WireGuard 配置文件: {type(exc).__name__}") from None


@asynccontextmanager
async def mihomo_exits(
    program: Path,
    identity: WireGuardNode,
    home: Path,
    nodes: Sequence[ExitNode],
    probe_url: str,
    *,
    timeout: float = _READY_S,
    stagger: float = 0.0,
    resolve: Callable[[str], Awaitable[list[str]]] = node_addresses,
    probe: Callable[[str, str, float], Awaitable[str | None]] = fetch_through,
) -> AsyncGenerator[MihomoExits]:
    """启动一个 mihomo 连接 ``nodes``, 逐个确认能访问 ``probe_url`` 后给出可用的出口; 退出时结束进程.

    ``identity`` 只使用属于账号的部分 (密钥、隧道地址、MTU). ``stagger``: 相邻两个节点开始连接的间隔 (秒),
    mihomo 在端口第一次收到请求时才与节点握手, 间隔由发出探测的时刻决定. 全部不通时仍给出空的 ``urls``, 由调用方判断.
    """
    if len({node.name for node in nodes}) != len(nodes):
        raise ValueError("节点名重复")
    if not probe_url.startswith("https://"):  # 节点不通时 mihomo 对 http 请求自行回答 502, 会被当成接通
        raise ValueError("探测网址必须是 https")
    if not await asyncio.to_thread(program.is_file):
        raise LineError(f"找不到 mihomo 程序: {program}")
    failed: dict[str, str] = {}
    resolved: list[_Resolved] = []
    ports: set[int] = set()
    answers = await asyncio.gather(*(resolve(node.host) for node in nodes), return_exceptions=True)
    for node, answer in zip(nodes, answers, strict=True):
        if isinstance(answer, LineError):
            failed[node.name] = str(answer)
            continue
        if isinstance(answer, BaseException):
            raise answer
        while (listen := await asyncio.to_thread(free_port)) in ports:
            pass
        ports.add(listen)
        resolved.append(_Resolved(node, answer[0], listen))
    if not resolved:
        yield MihomoExits(None, {}, failed)
        return
    secrets = (identity.private_key, identity.address, identity.preshared_key or "", identity.host)
    secrets += tuple(text for item in resolved for text in (item.server, item.node.host, item.node.public_key))
    line = await asyncio.to_thread(
        start_mihomo, program, exits_config(identity, resolved), home, resolved[0].listen, secrets
    )
    try:

        async def check(index: int, item: _Resolved) -> str | None:
            await asyncio.sleep(index * stagger)
            return await _wait_ready(line, f"http://127.0.0.1:{item.listen}", item.listen, probe_url, timeout, probe)

        problems = await asyncio.gather(*(check(i, item) for i, item in enumerate(resolved)))
        urls: dict[str, str] = {}
        for item, problem in zip(resolved, problems, strict=True):
            if problem is None:
                urls[item.node.name] = f"http://127.0.0.1:{item.listen}"
            else:
                failed[item.node.name] = problem
        logger.info("mihomo exits ready", ready=sorted(urls), failed=sorted(failed))
        yield MihomoExits(line, urls, failed)
    finally:
        await asyncio.shield(asyncio.to_thread(line.close))
