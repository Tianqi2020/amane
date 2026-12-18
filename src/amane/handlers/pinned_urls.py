"""(fork) 刮削时读取用户指定的详情页网址 (业务见 ``amane.aggregate.pinned``)."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import structlog

from ..enums import SiteName

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..db.repository import Repository
    from ..plugins.models import SourceDescriptor

logger = structlog.get_logger()


async def pinned_for_scrape(
    repo: Repository, number: str, variant: str, meta: Metadata | None, route: Collection[str]
) -> dict[str, str]:
    """这部片 (同号同 variant) 指定过的站 → 网址; 只留这次路由里的站 (路由外的站没有字段链, 取了也用不上, 记一条告警)."""
    found = meta if meta is not None else await repo.get_metadata_by_number(number, variant)
    if found is None or found.id is None:
        return {}
    rows = await repo.list_pinned_urls(found.id)
    allowed = {str(site) for site in route}
    outside = [row.site for row in rows if row.site not in allowed]
    if outside:
        logger.warning("pinned sites not in this content route, ignored", number=number, sites=outside)
    return {row.site: row.url for row in rows if row.site in allowed}


NO_DETAIL_PAGE_SITES: frozenset[str] = frozenset(
    str(site) for site in (SiteName.LOCAL_NFO, SiteName.R18DEV, SiteName.THEPORNDB, SiteName.JAVSTASH, SiteName.STASHDB)
)
"""没有可直接取的详情页的来源 (本机旧 NFO、离线镜像库、只有接口的站): 不能指定网址."""


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def pinnable_sites(route: Collection[str], descriptors: Collection[SourceDescriptor]) -> list[str]:
    """这部片的路由里能指定详情页的站 (保持路由顺序)."""
    builtin = {d.id for d in descriptors}
    return [str(site) for site in route if str(site) in builtin and str(site) not in NO_DETAIL_PAGE_SITES]


def check_pinned_url(
    site: str,
    url: str,
    *,
    route: Collection[str],
    descriptors: Collection[SourceDescriptor],
    base_url_override: str | None,
) -> str | None:
    """指定网址能不能用; 能用为 ``None``, 否则返回给用户看的原因."""
    if site in NO_DETAIL_PAGE_SITES:
        return f"{site} 没有可直接打开的详情页, 不能指定网址"
    if site not in pinnable_sites(route, descriptors):
        return f"{site} 不在这部片的内容类型的来源路由里, 指定了也用不上"
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "网址要以 http:// 或 https:// 开头"
    descriptor = next(d for d in descriptors if d.id == site)
    hosts = {_host(u) for u in (*descriptor.urls, *((base_url_override,) if base_url_override else ())) if u}
    if _host(url) not in hosts:
        return f"网址不是 {site} 的页面 (该站的域名: {', '.join(sorted(hosts))})"
    return None
