"""(fork) javdb 预告地址按需取 (详情页改版后页面里只有取地址用的接口网址, 见 ``crawlers/sites/javdb.py``).

只在图片步里别的来源都没有可用预告时调 (``media/trailer_fallback.find_trailer`` 的最后一步), 有别的预告的片一次请求都不发.
结果记在 javdb 快照的内部键 ``_preview`` (``at`` / ``url`` / ``reason``): 没取到的在「查无」记忆的期限内不再问.
开关 ``USE_JAVDB_WHEN_ONLY`` 关着时只记地址: 不下载、不进预告地址表.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.reconcile import base_site
from ..enums import SiteName
from ..media import trailer_fallback
from ..net.errors import SourceError
from ..sources.answered import miss_ttl

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..aggregate.models import AggregateResult
    from .scrape import CrawlerFactoryLike

__all__ = ["javdb_preview"]

MARK = "_preview"

logger = structlog.get_logger(__name__)


def _fresh_miss(mark: dict[str, Any], release: str | None, now: datetime) -> bool:
    try:
        at = datetime.fromisoformat(mark["at"])
    except KeyError, TypeError, ValueError:
        return False
    return not mark.get("url") and now - at < miss_ttl(release, now)


def javdb_preview(factory: CrawlerFactoryLike, result: AggregateResult) -> Callable[[], Awaitable[str | None]]:
    """给图片步用的取地址函数: 返回可下载的 javdb 预告地址; 没有 javdb 快照、没取到或开关关着返回 ``None``."""

    async def run() -> str | None:
        snap = next((v for k, v in result.raw.items() if base_site(k) == SiteName.JAVDB and v.get("source_url")), None)
        if snap is None:
            return None
        now = datetime.now(UTC)
        use = trailer_fallback.USE_JAVDB_WHEN_ONLY
        mark = snap.get(MARK) or {}
        if _fresh_miss(mark, result.metadata.release, now):
            return None
        if not use and mark.get("url"):
            return None  # 地址已经记着, 现在不用
        crawler = (await factory.get_crawlers([SiteName.JAVDB])).get(SiteName.JAVDB)
        preview = getattr(crawler, "preview_trailer", None)
        if preview is None:
            return None
        try:
            url, reason = await preview(snap["source_url"])
        except SourceError as exc:  # 限速 / 预算 / 网络: 不记「没有」, 下次照常问
            logger.warning("javdb preview not fetched", reason=str(exc.reason), url=snap["source_url"])
            return None
        snap[MARK] = {"at": now.isoformat(timespec="seconds"), "url": url, "reason": reason}
        logger.info("javdb preview asked", found=bool(url), reason=reason, url=snap["source_url"])
        if url is None or not use:
            return None
        snap["trailer_urls"] = [url]
        result.metadata.item_sources.setdefault("trailer_urls", {})[url] = SiteName.JAVDB
        return url

    return run
