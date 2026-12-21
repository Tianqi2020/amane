"""(fork) 「允许访问的网段」: 设置里网段写法的规范化, 与客户端地址的放行判定.

按请求放行的中间件见 ``api/client_access.py``; 约定见 ``docs/dev/api.md``「允许访问的网段」.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

logger = structlog.get_logger("amane.access")

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_ALLOWED_NETWORKS: tuple[str, ...] = ("192.168.0.0/16",)
"""默认只放行 192.168.x.x (家用路由器最常见的局域网段); 本机回环不在此列, 永远放行."""


def normalize_networks(items: Iterable[object]) -> list[str]:
    """规范成 ``ipaddress.ip_network`` 的标准写法 (主机位清零, 单个地址成 /32 或 /128), 去掉空项与重复项.

    写法不对抛 ``ValueError``, 信息里带原文, 设置页据此标出是哪一项.
    """
    networks: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"网段须是文字: {item!r}")
        text = item.strip()
        if not text:
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"网段写法不对: {text!r} (写成 192.168.0.0/16 这样的网段, 或单个地址)") from exc
        networks.append(str(network))
    return list(dict.fromkeys(networks))


@lru_cache(maxsize=16)
def parse_networks(items: tuple[str, ...]) -> tuple[IPNetwork, ...]:
    """设置里 (已规范化) 的网段 → 网段对象. 按元组缓存: 每个请求都要判定, 不必每次重新解析."""
    return tuple(ipaddress.ip_network(item, strict=False) for item in items)


def client_address(host: str) -> IPAddress | None:
    """客户端地址文字 → 地址对象. IPv4 映射的 IPv6 (``::ffff:a.b.c.d``) 还原成 IPv4, IPv6 区域号 (``%eth0``) 去掉.

    不是 IP 地址 (如主机名) 返回 None.
    """
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_loopback_client(host: str | None) -> bool:
    """本机发来的请求. ``host`` 为 None = 服务端没取到对端地址 (如连接已被重置), 不算本机."""
    address = client_address(host) if host is not None else None
    return address is not None and address.is_loopback


def client_allowed(host: str | None, networks: Sequence[IPNetwork]) -> bool:
    """本机永远放行; 其余地址须落在 ``networks`` 里. 没有地址或不是 IP 地址的一律拒绝."""
    address = client_address(host) if host is not None else None
    if address is None:
        return False
    return address.is_loopback or any(address in network for network in networks)


def log_access_policy(allowed_networks: Sequence[str], *, token_enabled: bool) -> None:
    """启动时记下放行的网段; 没开 API 口令又放行了局域网时提醒: 网段里的设备都能打开并修改设置."""
    logger.info("client access networks", allowed_networks=list(allowed_networks))
    if allowed_networks and not token_enabled:
        logger.warning(
            "lan access without api token",
            allowed_networks=list(allowed_networks),
            hint="API 口令没开: 这些网段里的任何设备都能打开页面并修改设置",
        )
