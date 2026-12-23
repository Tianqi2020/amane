"""(fork) 系列清单作品的封面兜底: DMM 的封面候选与 DVD 封套都没有时, 到自存封面的兜底站找.

DMM 一下架, 只引用 DMM 图床的站 (avwiki、javtrailers、jav321 等) 封面也跟着失效, 因此只问 ``COVER_HOSTS``; 存档站一部片要多次请求又容易被限流,
不问. 沿用影片刮削的设置: 有码类型的 ``rescue_routes`` 里没有的站、``field_blacklist`` 不许给封面的站不问, 顺序也按 ``rescue_routes``.

番号由爬虫按页面核对; 番号之外还要认出是同一部片才用它的封面: 站上记的商品编号与清单里的是同一个, 或与清单里的演员 / 发售日 / 标题过得了兜底身份核对
(``aggregate.rescue.judge_rescue``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..aggregate.identity import build_views
from ..aggregate.models import AggregatedMetadata
from ..aggregate.rescue import judge_rescue
from ..crawlers.editions import parse_cid
from ..crawlers.models import MediaMetadata, SearchQuery, film_actors
from ..enums import MetadataField, SiteName
from ..media.series_catalog_cache import ExtraCovers
from ..net.errors import FailureReason, SourceError
from ..parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from ..config.manager import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..crawlers.models import SeriesWork

logger = structlog.get_logger(__name__)

COVER_HOSTS: frozenset[str] = frozenset({SiteName.JAVDATABASE, SiteName.JPTT})
"""封面存在自己图床的兜底站."""
_ABSENT = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""站点答复了「没有这部片」; 其余失败算没答复, 过一阵再问."""


def cover_sites(hot: HotSettings) -> list[str]:
    """按设置可以问封面的站."""
    banned = {str(site) for site in hot.scraping.field_blacklist.get(MetadataField.THUMB_URLS, ())}
    route = hot.scraping.rescue_routes.get(ContentType.CENSORED, ())
    return [str(site) for site in route if str(site) in COVER_HOSTS and str(site) not in banned]


def same_film(work: SeriesWork, site: str, data: MediaMetadata) -> bool:
    """站 ``site`` 给的 ``data`` 就是清单里的 ``work``."""
    listed, found = parse_cid(work.content_id or ""), parse_cid(data.external_id or "")
    if listed is not None and found is not None and listed.product == found.product:
        return True
    reference = MediaMetadata(
        number=work.number, title=work.title, release=work.release, actors=film_actors(work.actors)
    )
    return judge_rescue(site, data, build_views([("series", reference)])).accepted


class SeriesCoverRescue:
    """``SeriesCatalogImageCache`` 的 ``more_covers``: 逐站给出封面候选, 前一站的封面下到了就不再问后一站."""

    def __init__(self, factory: CrawlerFactory, hot: Callable[[], HotSettings]) -> None:
        self._factory = factory
        self._hot = hot

    async def __call__(self, work: SeriesWork) -> AsyncIterator[ExtraCovers]:
        crawlers = await self._factory.get_crawlers(cover_sites(self._hot()))
        query = SearchQuery(
            number=work.number, partial_result=AggregatedMetadata(number=work.number, release=work.release)
        )
        for site, crawler in crawlers.items():
            try:
                data = await crawler.fetch(query)
            except SourceError as exc:
                yield ExtraCovers(transient=exc.reason not in _ABSENT)
                continue
            except Exception:
                logger.warning("series cover source failed", site=site, number=work.number, exc_info=True)
                yield ExtraCovers(transient=True)
                continue
            if data is None or not data.thumb_urls:
                continue
            if not same_film(work, site, data):
                logger.info("series cover source rejected", site=site, number=work.number)
                continue
            yield ExtraCovers(urls=tuple(data.thumb_urls))
