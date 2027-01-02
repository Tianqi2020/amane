"""(fork) javdb 预告地址按需取 (详情页改版后页面里只有取地址用的接口网址, 见 ``crawlers/sites/javdb.py``).

只在图片步里别的来源都没有可用预告时调 (``media/trailer_fallback.find_trailer`` 的最后一步), 有别的预告的片一次请求都不发.
结果记在 javdb 快照的内部键 ``_preview`` (``at`` / ``url`` / ``reason``): 没取到的在「查无」记忆的期限内不再问 (用户要求重取图片时照问).
每次聚合出的快照是重新生成的, 不带内部键; 写库 / 取地址之前要用 ``carry_preview_mark`` 从库里的快照接过来.
开关 ``USE_JAVDB_WHEN_ONLY`` 关着时只记地址: 不下载、不进预告地址表.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog

from ..aggregate.reconcile import base_site
from ..enums import SiteName
from ..media import trailer_fallback
from ..media.rejections import retry_requested
from ..net.errors import SourceError
from ..sources.answered import miss_ttl

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from ..aggregate.models import AggregateResult
    from .scrape import CrawlerFactoryLike

__all__ = ["carry_preview_mark", "javdb_preview"]

MARK = "_preview"

logger = structlog.get_logger(__name__)


@runtime_checkable
class _PreviewsTrailer(Protocol):
    async def preview_trailer(self, detail_url: str) -> tuple[str | None, str]: ...


def _fresh_miss(mark: dict[str, Any], release: str | None, now: datetime) -> bool:
    try:
        at = datetime.fromisoformat(mark["at"])
    except KeyError, TypeError, ValueError:
        return False
    return not mark.get("url") and now - at < miss_ttl(release, now)


def carry_preview_mark(raw: dict[str, dict], stored: Mapping[str, Any] | None) -> None:
    """把库里 javdb 快照的 ``_preview`` 接到本次的快照上 (就地改). 详情网址不同 (换了条目) 的不接."""
    for key, snap in raw.items():
        if base_site(key) != SiteName.JAVDB or MARK in snap:
            continue
        old = (stored or {}).get(key)
        if isinstance(old, dict) and MARK in old and old.get("source_url") == snap.get("source_url"):
            snap[MARK] = dict(old[MARK])


def javdb_preview(factory: CrawlerFactoryLike, result: AggregateResult) -> Callable[[], Awaitable[str | None]]:
    """给图片步用的取地址函数: 返回可下载的 javdb 预告地址; 没有 javdb 快照、没取到或开关关着返回 ``None``."""

    async def run() -> str | None:
        snap = next((v for k, v in result.raw.items() if base_site(k) == SiteName.JAVDB and v.get("source_url")), None)
        if snap is None:
            return None
        now = datetime.now(UTC)
        use = trailer_fallback.USE_JAVDB_WHEN_ONLY
        mark = snap.get(MARK) or {}
        if _fresh_miss(mark, result.metadata.release, now) and not retry_requested():  # 用户要求重取图片时再问一次
            return None
        if not use and mark.get("url"):
            return None  # 地址已经记着, 现在不用
        crawler = (await factory.get_crawlers([SiteName.JAVDB])).get(SiteName.JAVDB)
        if not isinstance(crawler, _PreviewsTrailer):
            return None
        try:
            url, reason = await crawler.preview_trailer(snap["source_url"])
        except SourceError as exc:  # 限速 / 预算 / 网络: 不记「没有」, 下次照常问
            logger.warning("javdb preview not fetched", reason=str(exc.reason), url=snap["source_url"])
            return None
        snap[MARK] = {"at": now.isoformat(timespec="seconds"), "url": url, "reason": reason}
        logger.info("javdb preview asked", found=bool(url), reason=reason, url=snap["source_url"])
        if url is None or not use:
            return None
        # 追加: 第一层快照里来源原有的地址不覆盖
        snap["trailer_urls"] = list(dict.fromkeys([*(snap.get("trailer_urls") or []), url]))
        result.metadata.item_sources.setdefault("trailer_urls", {})[url] = SiteName.JAVDB
        return url

    return run
