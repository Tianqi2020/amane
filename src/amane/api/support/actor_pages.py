"""(fork) 演员资料来源的页面网址: 从 ``Actor.raw`` 的站点快照取, 没采用的站也能打开核对."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


def snapshot_page_url(raw: Mapping[str, Any] | None, site: str) -> str | None:
    """该站快照的 ``source_url``; 没有快照、没有网址或不是 http(s) 网址时为 ``None``."""
    snapshot = (raw or {}).get(site)
    url = snapshot.get("source_url") if isinstance(snapshot, Mapping) else None
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    return url.strip() if parts.scheme in ("http", "https") and parts.netloc else None
