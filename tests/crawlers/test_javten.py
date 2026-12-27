"""javten 兜底来源: 页面全部是按推测结构构造的, 不是真实页面."""

from __future__ import annotations

from typing import Any

import pytest

from amane.config.manager import ScrapingConfig
from amane.crawlers import registry
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.javten import JavtenCrawler
from amane.enums import MetadataField, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

_BASE = "https://javten.com"
_SEARCH = f"{_BASE}/search?kw=NSPS-817"
_DETAIL_URL = f"{_BASE}/ja/jav/video/76434/NSPS-817"

_TABLE = """<html><head><title>NSPS-817 題名テスト - JAVten</title>
<link rel="canonical" href="https://javten.com/ja/jav/video/76434/NSPS-817"></head><body>
<nav><ul><li><span>女優</span><a href="/x">一覧</a></li></ul></nav>
<h1>NSPS-817 題名テスト</h1>
<table><tr><th>品番</th><td>NSPS-817</td></tr><tr><th>発売日</th><td>2019年07月05日</td></tr>
<tr><th>収録時間</th><td>120分</td></tr><tr><th>出演者</th><td><a>山田 花子</a> <a>佐藤愛</a></td></tr>
<tr><th>メーカー</th><td><a>メーカー甲</a></td></tr><tr><th>レーベル</th><td>----</td></tr></table></body></html>"""

_INLINE = """<html><body><h1>[NSPS-817] 題名テスト</h1>
<p><strong>配信開始日:</strong> 2019/07/05<br><strong>出演:</strong> <a>山田花子</a>、<a>佐藤愛</a><br>
<strong>メーカー:</strong> <a>メーカー甲</a></p><ul><li>収録時間: 120分</li></ul></body></html>"""

_JSON_LD = """<html><head><script type="application/ld+json">
{"@context":"https://schema.org","@type":"Movie","name":"NSPS-817 題名テスト","datePublished":"2019-07-05",
"duration":"PT2H0M","actor":[{"@type":"Person","name":"山田花子"},"佐藤愛"]}
</script></head><body></body></html>"""


class _Client:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.gets: list[str] = []

    async def get_html(self, url: str, **_: Any) -> str:
        self.gets.append(url)
        return self.pages[url]

    def account_picker(self) -> None:
        return None


def _crawler(pages: dict[str, str]) -> tuple[JavtenCrawler, _Client]:
    client = _Client(pages)
    crawler = JavtenCrawler.__new__(JavtenCrawler)
    crawler.client = client  # type: ignore[assignment]
    crawler.name = SiteName.JAVTEN
    crawler.base_url = _BASE  # type: ignore[misc]
    return crawler, client


def test_registration_and_defaults() -> None:
    assert registry.get(SiteName.JAVTEN) is JavtenCrawler
    profile = JavtenCrawler.profile()
    assert profile.needs_browser and not profile.solver_only
    assert profile.traits == {SourceTrait.RESCUE}
    assert profile.rescue_fields == {MetadataField.ACTORS}
    scraping = ScrapingConfig()
    assert scraping.rescue_routes[ContentType.CENSORED][-1] == SiteName.JAVTEN
    config = scraping.site_config[SiteName.JAVTEN]
    assert config.proxy is None
    assert (config.rate_limit, config.max_concurrency) == (0.1, 1)


@pytest.mark.asyncio
async def test_single_hit_lands_on_detail_and_page_is_reused() -> None:
    crawler, client = _crawler({_SEARCH: _TABLE})
    url = await crawler._search(SearchQuery(number="NSPS-817"))
    assert url is not None and url == _DETAIL_URL
    meta = await crawler._scrape(url)
    assert meta is not None
    assert client.gets == [_SEARCH]
    assert meta.number == "NSPS-817"
    assert meta.title == "題名テスト"
    assert meta.release == "2019-07-05"
    assert meta.runtime == 120
    assert meta.studio == "メーカー甲"
    assert [a.name for a in meta.actors] == ["山田花子", "佐藤愛"]


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [_INLINE, _JSON_LD])
async def test_result_list_and_other_layouts(page: str) -> None:
    listing = """<a href="/ja/jav/video/1/NSPS-81">x</a><a href="/tw/jav/video/76434/NSPS-817">y</a>
<a href="https://evil.example/ja/jav/video/2/NSPS-817">z</a>"""
    crawler, _ = _crawler({_SEARCH: listing, _DETAIL_URL: page})
    url = await crawler._search(SearchQuery(number="NSPS-817"))
    assert url is not None and url == _DETAIL_URL
    meta = await crawler._scrape(url)
    assert meta is not None
    assert (meta.title, meta.release, meta.runtime) == ("題名テスト", "2019-07-05", 120)
    assert [a.name for a in meta.actors] == ["山田花子", "佐藤愛"]


@pytest.mark.asyncio
async def test_only_other_numbers_is_a_miss() -> None:
    crawler, _ = _crawler({_SEARCH: '<a href="/ja/jav/video/1/NSPS-81">x</a>'})
    assert await crawler._search(SearchQuery(number="NSPS-817")) is None


@pytest.mark.asyncio
async def test_unrecognized_search_page_is_an_error() -> None:
    crawler, _ = _crawler({_SEARCH: "<html><body>?</body></html>"})
    with pytest.raises(SourceError) as caught:
        await crawler._search(SearchQuery(number="NSPS-817"))
    assert caught.value.reason is FailureReason.PARSE_ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        "<html><body><h1>出错了</h1></body></html>",
        _TABLE.replace("<td>NSPS-817</td>", "<td>ABC-001</td>"),
    ],
)
async def test_wrong_or_unknown_detail_page_is_not_used(page: str) -> None:
    crawler, _ = _crawler({_DETAIL_URL: page})
    assert await crawler._scrape(_DETAIL_URL) is None
    with pytest.raises(SourceError):
        await crawler._scrape_hit(_DETAIL_URL)


def test_accepts_only_censored() -> None:
    crawler, _ = _crawler({})
    assert crawler.accepts(SearchQuery(number="NSPS-817"))
    assert not crawler.accepts(SearchQuery(number="FC2-123456", content_type=ContentType.FC2))
