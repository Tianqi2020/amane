"""(fork) Q187: fc2ppvdb 来源 (fc2cmadb.com) 慢速、不产出演员; 认不出的 200 页按暂时失败, 不当「站内没有」(清单 E-15)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.config.manager import default_site_rate
from amane.crawlers import registry
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.fc2cmadb import FC2CMADBCrawler
from amane.enums import SiteName
from amane.net.errors import SourceError


def test_q187_source_is_slow_and_served_by_fc2cmadb() -> None:
    assert registry.get(SiteName.FC2PPVDB) is FC2CMADBCrawler
    assert default_site_rate(SiteName.FC2PPVDB) == pytest.approx(0.2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        "<html><body><p>Access denied</p></body></html>",
        '<script data-page="app" type="application/json">{"component":"Auth/Login","props":{}}</script>',
        "",
    ],
    ids=["no inertia data", "other component", "empty"],
)
async def test_q187_unrecognised_page_is_a_failure_not_a_miss(page: str) -> None:
    web = AsyncMock()
    web.get_text.return_value = page
    with pytest.raises(SourceError):
        await FC2CMADBCrawler(HttpClient(web=web)).fetch(SearchQuery(number="FC2-1389730"))
