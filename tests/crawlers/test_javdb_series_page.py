"""(fork, 清单 A-21) javdb 影片页的系列链接与按需抓系列页."""

import pytest

from amane.crawlers.series_page import series_page_wanted
from amane.crawlers.sites.javdb import JavDBCrawler
from amane.net.errors import RequestError

_DETAIL = """<a class="button is-white copy-to-clipboard" data-clipboard-text="AAA-001"></a>
<h2 class="title is-4"><strong class="current-title">片名</strong></h2>
<div class="panel-block"><strong>系列:</strong> <span class="value"><a href="/series/Ab12">某系列</a></span></div>"""
_LIST = """<div class="movie-list"><div class="item"><a class="box" href="/v/1">
<div class="video-title"><strong>AAA-000</strong> 第一部</div></a></div>
<div class="item"><a class="box" href="/v/2"><div class="video-title"><strong>AAA-001</strong> 第二部</div></a></div></div>"""


class _Client:
    def __init__(self, fail: bool = False) -> None:
        self.urls: list[str] = []
        self.fail = fail

    async def get_html(self, url: str, **kwargs: object) -> str:
        self.urls.append(url)
        if "/series/" not in url:
            return _DETAIL
        if self.fail:
            raise RequestError(url, "boom")
        return _LIST


def _crawler(client: _Client) -> JavDBCrawler:
    crawler = JavDBCrawler.__new__(JavDBCrawler)
    crawler.client = client  # type: ignore[assignment]
    crawler.base_url = "https://javdb.com"
    crawler.cookies = None
    return crawler


@pytest.mark.asyncio
async def test_series_page_is_fetched_only_when_wanted() -> None:
    client = _Client()
    data = await _crawler(client)._scrape("https://javdb.com/v/x")
    assert data is not None and data.series_page == "/series/Ab12" and data.series_works == []
    assert len(client.urls) == 1
    assert "series_works" not in data.source_dump()
    with series_page_wanted(lambda number, series: (number, series) == ("AAA-001", "某系列")):
        data = await _crawler(client)._scrape("https://javdb.com/v/x")
    assert data is not None and data.series_works == [["AAA-000", "第一部"], ["AAA-001", "第二部"]]
    assert client.urls[-1] == "https://javdb.com/series/Ab12?locale=zh"


@pytest.mark.asyncio
async def test_unavailable_series_page_keeps_the_detail() -> None:
    with series_page_wanted(lambda number, series: True):
        data = await _crawler(_Client(fail=True))._scrape("https://javdb.com/v/x")
    assert data is not None and data.series == "某系列" and data.series_works == []
