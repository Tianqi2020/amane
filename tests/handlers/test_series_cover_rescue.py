"""系列作品的封面兜底: 问哪些站、是不是同一部片、站没答复与没有这部片的区别."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config.manager import HotSettings
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import MediaMetadata, SearchQuery, SeriesWork, film_actors
from amane.enums import MetadataField, SiteName
from amane.handlers.series_cover_rescue import SeriesCoverRescue, cover_sites, same_film
from amane.media.series_catalog_cache import ExtraCovers
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Collection

COVER = "https://img.example.com/abc-214.jpg"
WORK = SeriesWork(
    number="ABC-214", content_id="h_123abc00214", title="An English Title", release="2015-04-01", actors=["佐藤花子"]
)


@pytest.mark.parametrize(
    ("route", "banned", "expected"),
    [
        (None, (), ["javdatabase", "jptt"]),
        ([SiteName.JPTT, SiteName.WAYBACK_DMM, SiteName.AVWIKI, SiteName.JAVDATABASE], (), ["jptt", "javdatabase"]),
        ([SiteName.AVWIKI], (), []),
        (None, (SiteName.JAVDATABASE,), ["jptt"]),
    ],
)
def test_cover_sites_follow_the_rescue_settings(
    route: list[SiteName] | None, banned: Collection[SiteName], expected: list[str]
) -> None:
    hot = HotSettings()
    if route is not None:
        hot.scraping.rescue_routes[ContentType.CENSORED] = [str(site) for site in route]
    hot.scraping.field_blacklist = {MetadataField.THUMB_URLS: [str(site) for site in banned]}
    assert cover_sites(hot) == expected


def _found(**extra: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": "ABC-214", "thumb_urls": [COVER], **extra})


@pytest.mark.parametrize(
    ("site", "data", "expected"),
    [
        pytest.param("jptt", _found(actors=film_actors(["佐藤花子"])), True, id="演员一致"),
        pytest.param("jptt", _found(actors=film_actors(["鈴木桃子"])), False, id="同番号的另一部"),
        pytest.param("jptt", _found(), False, id="没有演员可比"),
        pytest.param("javdatabase", _found(external_id="123abc214"), False, id="商品编号店铺前缀不同"),
        pytest.param("javdatabase", _found(external_id="h_123abc214"), True, id="同一商品编号"),
        pytest.param("javdatabase", _found(release="2015-04-01"), False, id="只有发售日对得上"),
        pytest.param("javdatabase", _found(external_id="", source_url=""), False, id="没有编号"),
    ],
)
def test_same_film(site: str, data: MediaMetadata, expected: bool) -> None:
    assert same_film(WORK, site, data) is expected


def test_without_listed_facts_only_the_product_code_counts() -> None:
    bare = SeriesWork(number="ABC-214")
    assert not same_film(bare, "jptt", _found(actors=film_actors(["佐藤花子"])))
    assert not same_film(bare, "javdatabase", _found(external_id="h_123abc214"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param(_found(external_id="h_123abc214"), [ExtraCovers((COVER,))], id="有封面"),
        pytest.param(_found(external_id="h_123abc214", thumb_urls=[]), [], id="有这部片没有封面"),
        pytest.param(_found(external_id="h_999abc214"), [], id="另一部片"),
        pytest.param(None, [], id="没有这部片"),
        pytest.param(SourceError(FailureReason.NOT_FOUND, http_status=404), [ExtraCovers()], id="404"),
        pytest.param(SourceError(FailureReason.TIMEOUT), [ExtraCovers(transient=True)], id="超时"),
        pytest.param(RuntimeError("boom"), [ExtraCovers(transient=True)], id="意外错误"),
    ],
)
async def test_each_site_answer(answer: MediaMetadata | Exception | None, expected: list[ExtraCovers]) -> None:
    crawler = AsyncMock()
    crawler.fetch.side_effect = [answer]
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdatabase": crawler}
    rescue = SeriesCoverRescue(factory, HotSettings)
    assert [covers async for covers in rescue(WORK)] == expected
    query = crawler.fetch.call_args.args[0]
    assert isinstance(query, SearchQuery) and query.number == "ABC-214"
    assert query.partial_result is not None and query.partial_result.release == "2015-04-01"
