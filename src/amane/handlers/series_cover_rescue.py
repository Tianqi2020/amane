"""(fork) 系列清单作品的封面兜底: DMM 的封面候选与 DVD 封套都没有时, 到别处找.

DMM 一下架, 只引用 DMM 图床的站 (avwiki、javtrailers、jav321 等) 封面也跟着失效, 因此只问 ``COVER_HOSTS``. 沿用影片刮削的设置: 有码类型的
``rescue_routes`` 里没有的站、``field_blacklist`` 不许给封面的站不问, 顺序也按 ``rescue_routes``.

- 网页存档 (``wayback_dmm``): 找作品自己的 DMM 封面地址当年的副本. 地址里就是商品编号, 不用再核对身份. 存档答复没有的地址记进第一层
  (同剧照存档兜底的负缓存), ``ARCHIVE_RECHECK_HOURS`` 内不再查; 请求都过存档门.
- 自存封面的站: 番号由爬虫按页面核对; 番号之外还要认出是同一部片才用: 站上记的商品编号与清单里的是同一个, 或与清单里的演员 / 发售日 / 标题
  过得了兜底身份核对 (``aggregate.rescue.judge_rescue``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import structlog

from ..aggregate.identity import build_views
from ..aggregate.models import AggregatedMetadata
from ..aggregate.rescue import judge_rescue
from ..crawlers.editions import parse_cid
from ..crawlers.http import HttpClient
from ..crawlers.models import MediaMetadata, SearchQuery, film_actors
from ..crawlers.sites.dmm_cdn import PICS_CDN
from ..enums import MetadataField, SiteName
from ..media.archive_still import SnapshotDownloader, archive_key, find_snapshot_200, known_missing
from ..media.series_catalog_cache import ExtraCovers
from ..net.errors import FailureReason, SourceError
from ..parsing import ContentType
from ..sources import resource_context as rc

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from ..config.manager import HotSettings
    from ..crawlers.factory import CrawlerFactory
    from ..crawlers.models import SeriesWork
    from ..net.http import WebClient

logger = structlog.get_logger(__name__)

ARCHIVE: str = SiteName.WAYBACK_DMM
COVER_HOSTS: frozenset[str] = frozenset({ARCHIVE, SiteName.JAVDATABASE, SiteName.JPTT})
"""DMM 下架后仍可能有封面的兜底站: 网页存档, 与封面存在自己图床的站."""
ARCHIVE_COVERS = 12
"""一部作品最多到存档查几个封面地址 (每个至少一次请求, 存档请求之间要隔几秒). 候选依次是自己的封面、自己的 DVD 封套、原片的 DVD 封套, 通常不超过 11 个."""
ARCHIVE_RECHECK_HOURS = 24.0 * 90
"""存档答复没有的地址隔多久再查: 已下架的地址不会再有新的正常副本."""
_ABSENT = frozenset({FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA})
"""站点答复了「没有这部片」; 其余失败算没答复, 过一阵再问."""


def cover_sites(hot: HotSettings) -> list[str]:
    """按设置可以问封面的站."""
    banned = {str(site) for site in hot.scraping.field_blacklist.get(MetadataField.THUMB_URLS, ())}
    route = hot.scraping.rescue_routes.get(ContentType.CENSORED, ())
    return [str(site) for site in route if str(site) in COVER_HOSTS and str(site) not in banned]


def archived_originals(work: SeriesWork) -> list[str]:
    """到存档查的封面原址: 只有标准图床的地址被大量存过, 高清图床的副本不查."""
    urls = (url.split("?", 1)[0] for url in (*work.covers(), *work.dvd_covers))
    return [url for url in dict.fromkeys(urls) if url.startswith(f"{PICS_CDN}/")][:ARCHIVE_COVERS]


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

    def __init__(self, factory: CrawlerFactory, hot: Callable[[], HotSettings], client: WebClient | None) -> None:
        self._factory = factory
        self._hot = hot
        self._client = client

    async def __call__(self, work: SeriesWork) -> AsyncIterator[ExtraCovers]:
        sites = cover_sites(self._hot())
        crawlers = await self._factory.get_crawlers(site for site in sites if site != ARCHIVE)
        for site in sites:
            if site == ARCHIVE:
                async for covers in self._archived(work):
                    yield covers
                continue
            if (crawler := crawlers.get(site)) is None:
                continue
            query = SearchQuery(
                number=work.number, partial_result=AggregatedMetadata(number=work.number, release=work.release)
            )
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

    async def _archived(self, work: SeriesWork) -> AsyncIterator[ExtraCovers]:
        """存档里的 DMM 封面副本; 存档没答复 (限速、排队超时、不可达) 就不再查这部的其余地址."""
        if self._client is None:
            return
        http = HttpClient(web=self._client)
        for original in archived_originals(work):
            key = archive_key(original)
            if await known_missing(key, ARCHIVE_RECHECK_HOURS):
                continue
            try:
                snapshot = await find_snapshot_200(http, original)
            except SourceError as exc:
                logger.warning("series cover archive lookup failed", number=work.number, error=str(exc))
                yield ExtraCovers(transient=True)
                return
            if snapshot is None:
                await rc.note_resource_fetch(
                    key, rc.OUTCOME_ARCHIVE_MISSING, kind="cover", detail={"original_url": original}
                )
                continue
            downloader = cast("WebClient", SnapshotDownloader(self._client, http, snapshot.raw_url))
            yield ExtraCovers(urls=(snapshot.raw_url,), client=downloader)
