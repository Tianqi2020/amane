"""(fork) 演员资料来源的页面网址: 从 ``Actor.raw`` 的站点快照取, 没采用的站也能打开核对.

演员页的「来源链接」只列采用的站, 没采用的站列在「资料来源核对」里, 两处都能点开."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from ...aggregate.actor_identity import SiteStatus
from ...crawlers.actor.sites.sougouwiki import page_url
from ...db.models import Actor
from ...enums import SiteName

_WIKI_BASE_URL = "https://seesaawiki.jp"


def snapshot_page_url(raw: Mapping[str, Any] | None, site: str) -> str | None:
    """该站快照的 ``source_url``; 没有快照、没有网址或不是 http(s) 网址时为 ``None``."""
    snapshot = (raw or {}).get(site)
    if not isinstance(snapshot, Mapping):
        return None
    url = snapshot.get("source_url")
    if url is None and site == SiteName.SOUGOUWIKI and isinstance(name := snapshot.get("name"), str):
        url = page_url(_WIKI_BASE_URL, name)  # 早先的快照没存网址; 该站页面地址由页面主名直接拼出
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if parts.scheme in ("http", "https") and parts.netloc else None


def used_page_urls(actor: Actor, statuses: Mapping[str, str]) -> dict[str, str]:
    """采用的站的页面网址. ``statuses`` 是身份记录 站 -> 处置; 没有记录的站 (没核对过) 照旧列出."""
    dropped = {site for site, status in statuses.items() if status not in ("", SiteStatus.ACCEPTED)}
    urls = dict(actor.source_urls or {})
    for site, status in statuses.items():
        if status == SiteStatus.ACCEPTED and site not in urls and (url := snapshot_page_url(actor.raw, site)):
            urls[site] = url
    return {site: url for site, url in urls.items() if site not in dropped}
