"""(fork, 清单 A-21) javdb 影片页的系列链接与按需抓系列页."""

import asyncio
import gzip
from pathlib import Path

import pytest

from amane.crawlers.series_page import series_page_wanted, stored_series_works
from amane.crawlers.sites.javdb import JavDBCrawler
from amane.handlers import site_failures
from amane.handlers.models import ScrapePayload
from amane.net.errors import RequestError, SourceError
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord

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
    with series_page_wanted(lambda number, series, title: (number, series, title) == ("AAA-001", "某系列", "片名")):
        data = await _crawler(client)._scrape("https://javdb.com/v/x")
    assert data is not None and data.series_works == [["AAA-000", "第一部"], ["AAA-001", "第二部"]]
    assert client.urls[-1] == "https://javdb.com/series/Ab12?locale=zh"


@pytest.mark.asyncio
async def test_stored_series_works_are_kept_without_refetching() -> None:
    client = _Client()
    kept = stored_series_works({"javdb": {"series": "某系列", "series_works": [["AAA-000", "第一部"]]}})
    with series_page_wanted(lambda number, series, title: True, kept=kept):
        data = await _crawler(client)._scrape("https://javdb.com/v/x")
    assert data is not None and data.series_works == [["AAA-000", "第一部"]]
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_unavailable_series_page_keeps_the_detail() -> None:
    with series_page_wanted(lambda number, series, title: True):
        data = await _crawler(_Client(fail=True))._scrape("https://javdb.com/v/x")
    assert data is not None and data.series == "某系列" and data.series_works == []


@pytest.mark.asyncio
async def test_failed_series_page_is_retried_like_a_film_page_failure() -> None:
    """系列页连不上: 详情页照用, 这个站按单站重试机制排一次只重做它的刮削."""
    failed: dict[str, SourceError] = {}
    with series_page_wanted(lambda number, series, title: True, failed):
        data = await _crawler(_Client(fail=True))._scrape("https://javdb.com/v/x")
    assert data is not None and data.series == "某系列"
    assert list(failed) == ["javdb"]
    outcomes = [SiteOutcomeRecord(site="javdb", outcome=SiteOutcomeKind.OK)]
    found = site_failures.classify([*outcomes, *site_failures.page_failures(failed)])
    assert found.network == ["javdb"] and found.ok == ["javdb"]
    plan = site_failures.scrape_retry(ScrapePayload(number="AAA-001"), found, partial=True)
    assert plan is not None and plan.payload is not None
    assert plan.payload["only_sites"] == ["javdb"] and plan.payload["fresh_sites"] == ["javdb"]


def test_saved_real_series_page_lists_the_other_films() -> None:
    """游客取到的真实系列页 (只留标题与作品列表): 解析出番号和片名."""
    page = gzip.decompress((Path(__file__).parent / "fixtures" / "javdb" / "series_page.html.gz").read_bytes())

    class _Page(_Client):
        async def get_html(self, url: str, **kwargs: object) -> str:
            return page.decode("utf-8")

    works = dict(asyncio.run(_crawler(_Page())._series_works("/series/ZvDJ")))
    assert list(works) == [
        "SNOS-389",
        "SONE-556",
        "SSIS-367",
        "SSIS-118",
        "SSIS-001",
        "SSNI-808",
        "SSNI-689",
        "SSNI-647",
    ]
    name = "一ヶ月間の禁欲の果てに彼女の親友と僕が浮気SEXだけに没頭した彼女不在の2日間。"
    assert works["SSIS-367"] == f"{name} 小島みなみ"
    assert sum(title.startswith(name) for title in works.values()) == 4  # SSIS-001 是另一写法, SSNI-689 是别的片名


@pytest.mark.asyncio
async def test_series_page_address_keeps_its_own_query() -> None:
    client = _Client()
    await _crawler(client)._series_works("/series/Ab12?f=download")
    await _crawler(client)._series_works("/series/Ab12?locale=en")
    assert client.urls == [
        "https://javdb.com/series/Ab12?f=download&locale=zh",
        "https://javdb.com/series/Ab12?locale=en",
    ]
