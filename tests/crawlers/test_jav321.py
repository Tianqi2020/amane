"""(fork) jav321 只当简介兜底: 声明 RESCUE 与只补简介, 默认挂在有码兜底链 surugaya 之后、不进主路由."""

from unittest.mock import AsyncMock

import pytest

from amane.config import ScrapingConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.jav321 import Jav321Crawler
from amane.enums import MetadataField, SiteName
from amane.net.errors import SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait


def test_profile_is_a_plot_and_empty_cast_rescue_source() -> None:
    profile = Jav321Crawler.profile()
    assert SourceTrait.RESCUE in profile.traits
    assert profile.rescue_fields == frozenset({MetadataField.PLOT, MetadataField.ACTORS})


@pytest.mark.parametrize("content_type", list(ContentType))
def test_default_routes(content_type: ContentType) -> None:
    scraping = ScrapingConfig()
    rescue = [str(s) for s in scraping.rescue_routes.get(content_type, [])]
    assert ("jav321" in rescue) is (content_type is ContentType.CENSORED)
    if content_type is ContentType.CENSORED:
        assert rescue[rescue.index("surugaya") + 1] == "jav321"
    assert "jav321" not in [str(s) for s in scraping.content_routes.get(content_type, [])]


def test_site_default_rate() -> None:
    assert ScrapingConfig().site_config[SiteName.JAV321].rate_limit == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_challenged_search_is_retryable_not_a_miss() -> None:
    """(fork) Q291: 检索被质询时按暂时失败, 不记成「没有」."""
    web = AsyncMock()
    web.post_content.return_value = b"<html><head><title>Just a moment...</title></head><body></body></html>"
    web.post_text.return_value = "<html><head><title>Just a moment...</title></head><body></body></html>"
    with pytest.raises(SourceError):
        await Jav321Crawler(client=HttpClient(web=web)).fetch(SearchQuery("ABC-001"))
