"""(fork) 出站地址判定的 DNS 查询走 TCP.

``EgressPolicy`` 按本机解析结果判内网. 局域网里的路由器 / DNS 过滤可能在途中改写 UDP 53 的应答 (把公网图床答成
127.x 一类地址), 系统解析器 (``getaddrinfo``) 走的正是 UDP, 判定因此把可达的公网主机误判为内网; 同一台 DNS 服务器
经 TCP 查询给的是真实地址. 这里用系统配置的 DNS 服务器做 TCP 查询 (A 与 AAAA), 查不到时返回 ``None``,
由调用方退回系统解析器: hosts 文件里的名字、单段主机名、TCP 不通的服务器都走原路.

DNS 服务器列表在第一次查询时从系统配置读出并沿用到进程结束 (``_state``), 改了系统 DNS 要重启生效.
TCP 被丢包时每次查询都要等满时限, 因此一次超时后暂停 TCP 查询一段时间, 其间直接走系统解析器.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from functools import cache
from ipaddress import ip_address

import dns.asyncresolver
import dns.exception
import dns.rdatatype
import dns.resolver
import structlog

logger = structlog.get_logger()

TCP_DNS_TIMEOUT = 3.0
"""单次 TCP 查询 (A 或 AAAA) 的总时限, 秒. 超时按「查不到」处理, 交回系统解析器."""

TCP_DNS_PAUSE = 60.0
"""TCP 查询超时后暂停的秒数."""

_RECORD_TYPES = (dns.rdatatype.A, dns.rdatatype.AAAA)


@dataclass
class _TcpDns:
    resolver: dns.asyncresolver.Resolver
    paused_until: float = 0.0


@cache
def _state() -> _TcpDns | None:
    """按系统配置建的解析器; 读不到任何 DNS 服务器时为 ``None`` (整进程不再尝试)."""
    try:
        resolver = dns.asyncresolver.Resolver()
    except (dns.resolver.NoResolverConfiguration, OSError) as exc:
        logger.info("tcp dns unavailable, using the system resolver", error=str(exc))
        return None
    if not resolver.nameservers:
        return None
    resolver.lifetime = TCP_DNS_TIMEOUT
    resolver.timeout = TCP_DNS_TIMEOUT
    return _TcpDns(resolver)


def _queryable(host: str) -> bool:
    """值得发 DNS 查询的主机名: IP 字面量与单段主机名 (``localhost`` 等只在 hosts 文件里) 不查."""
    name = host.strip(".")
    if "." not in name:
        return False
    try:
        ip_address(name)
    except ValueError:
        return True
    return False


async def _query(state: _TcpDns, host: str, rdtype: dns.rdatatype.RdataType) -> set[str]:
    try:
        answer = await state.resolver.resolve(host, rdtype, tcp=True, search=False, raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN, dns.resolver.NoAnswer:
        return set()
    except dns.resolver.LifetimeTimeout:
        state.paused_until = time.monotonic() + TCP_DNS_PAUSE
        logger.info("tcp dns timed out, pausing", host=host, seconds=TCP_DNS_PAUSE)
        return set()
    except (dns.exception.DNSException, OSError) as exc:
        logger.debug("tcp dns query failed", host=host, rdtype=dns.rdatatype.to_text(rdtype), error=str(exc))
        return set()
    return {str(record.address) for record in answer}


async def resolve_tcp(host: str) -> set[str] | None:
    """经 TCP 向系统 DNS 服务器查 ``host`` 的 A / AAAA 记录.

    没有可查的服务器、名字不值得查、处于超时暂停期、查无结果或失败时为 ``None``."""
    if not host or not _queryable(host):
        return None
    state = _state()
    if state is None or time.monotonic() < state.paused_until:
        return None
    results = await asyncio.gather(*(_query(state, host, rdtype) for rdtype in _RECORD_TYPES))
    found = set().union(*results)
    return found or None
