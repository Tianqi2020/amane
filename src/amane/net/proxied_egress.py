"""(fork) 经代理发出的请求, 站点域名不按本机解析结果判内网.

``EgressPolicy.ensure_allowed`` 按本机 DNS 的应答判内网. 请求经 HTTP 代理 (或 ``socks5h`` / ``socks4a``) 发出时,
连接目标由代理解析, 本机应答不是连接目标: 本机 DNS 应答被改写 (路由器或 fake-IP 把图床答成回环段) 时,
照它判定会把经代理能正常下载的站点图床误判为内网, 尺寸核对、图片代理、系列图片缓存因此整批失败.

只对已登记站点的域名放宽: 来源入口的主机 (去掉 ``www.``) 与图床域, 含子域. 这些域名的指向由公网 DNS 决定,
第三方数据改不了, 经代理时只校验协议. 其余主机、IP 字面量、直连与本机解析的代理 (``socks5`` / ``socks4``) 仍走
``EgressPolicy.ensure_allowed``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from ipaddress import ip_address
from urllib.parse import urlsplit

from .egress import EgressPolicy, ensure_http_scheme

_REMOTE_RESOLVING_SCHEMES = frozenset({"http", "https", "socks5h", "socks4a"})
"""由代理解析主机名的代理协议. ``socks5`` / ``socks4`` 由 curl 在本机解析后把地址交给代理, 本机应答就是连接目标."""

_WWW = "www."


def resolves_remotely(proxy: str | None) -> bool:
    """经这个代理发出的请求由代理解析主机名; ``None`` (直连) 与本机解析的 SOCKS 为假."""
    if not proxy:
        return False
    try:
        scheme = urlsplit(proxy).scheme.lower()
    except ValueError:
        return False
    return scheme in _REMOTE_RESOLVING_SCHEMES


def _is_ip(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _normalize(host: str | None) -> str | None:
    """可登记的站点域: 小写、去掉首尾的点与 ``www.``; IP 字面量与单段主机名 (``localhost`` 等) 不算."""
    if not host:
        return None
    name = host.strip(".").lower()
    name = name.removeprefix(_WWW)
    if "." not in name or _is_ip(name):
        return None
    return name


def site_domains(site_urls: Mapping[str, Iterable[str]], asset_domains: Mapping[str, Iterable[str]]) -> frozenset[str]:
    """各来源入口的主机与图床域 (``CrawlerProfile.asset_domains``), 按 ``_normalize`` 规整."""
    found: set[str] = set()
    for urls in site_urls.values():
        for url in urls:
            try:
                host = urlsplit(url).hostname
            except ValueError:
                continue
            if (name := _normalize(host)) is not None:
                found.add(name)
    for domains in asset_domains.values():
        for domain in domains:
            if (name := _normalize(domain)) is not None:
                found.add(name)
    return frozenset(found)


def in_site_domains(host: str | None, domains: frozenset[str]) -> bool:
    """``host`` 是登记的站点域或其子域; IP 字面量一律不是."""
    if not host or not domains:
        return False
    name = host.strip(".").lower()
    if _is_ip(name):
        return False
    labels = name.split(".")
    return any(".".join(labels[i:]) in domains for i in range(len(labels) - 1))


async def ensure_allowed(
    policy: EgressPolicy,
    url: str,
    *,
    domains: frozenset[str],
    proxied: Callable[[str], bool],
) -> None:
    """``policy`` 的判定, 但主机是站点域名且 ``proxied(host)`` 为真时只校验协议 (连接目标由代理解析).

    ``proxied`` 回答这个主机的请求是否一定经由代理解析主机名的代理发出, 由 ``WebClient`` 按站点代理与代理池给出."""
    if not policy.allow_private:
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if host and in_site_domains(host, domains) and proxied(host):
            ensure_http_scheme(url)
            return
    await policy.ensure_allowed(url)
