"""(fork) avwikidb 兜底来源. 页面全是按描述手写的 **合成页** (不是站点真实页面), 只验证按标签定位与归类; 网络一律用假客户端."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.aggregate.rescue import EMPTY_CAST_ONLY_SITES
from amane.config.manager import ScrapingConfig
from amane.crawlers import registry
from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.avwikidb import AvWikiDbCrawler, page_url, parse_work_page
from amane.enums import MetadataField, SiteName
from amane.net.errors import FailureReason, SourceError
from amane.parsing import ContentType
from amane.sources.reparse import SUPPORTED_SITES, ReplayWebClient, StoredPage

BASE = "https://avwikidb.com"
URL = f"{BASE}/work/TEST-002/"


def _table(number: str = "TEST-002", cast: str = '<a href="/a/1">テスト花子</a><a href="/a/2">テスト桜</a>') -> str:
    return (
        "<html><body><nav><a>シリーズ</a><a>監督</a></nav>"
        "<h1>【TEST-002】テスト作品の題名</h1><table>"
        f"<tr><th>品番</th><td>{number}</td></tr><tr><th>出演</th><td>{cast}</td></tr>"
        "<tr><th>レーベル</th><td>テストレーベル</td></tr><tr><th>シリーズ</th><td>---</td></tr>"
        "<tr><th>監督</th><td>テスト監督</td></tr><tr><th>配信開始日</th><td>2025/3/7</td></tr>"
        "<tr><th>収録時間</th><td>120分</td></tr></table></body></html>"
    )


_LIST = (
    "<html><body><h1>テスト作品</h1><div>"
    "<div><span>品番</span></div><div>TEST-002</div><dl><dt>出演：</dt><dd>テスト花子、テスト桜</dd>"
    "<dt>配信開始日</dt><dd>2025年3月7日</dd></dl></div></body></html>"
)


def _crawler(text: str) -> tuple[AvWikiDbCrawler, AsyncMock]:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = text
    return AvWikiDbCrawler(client=client), client


def test_parse_table_layout() -> None:
    meta = parse_work_page(_table(), URL, "TEST-002")
    assert meta is not None
    assert [a.name for a in meta.actors] == ["テスト花子", "テスト桜"]
    assert (meta.number, meta.title, meta.publisher, meta.series) == (
        "TEST-002",
        "テスト作品の題名",
        "テストレーベル",
        None,
    )
    assert (meta.directors, meta.release, meta.runtime) == (["テスト監督"], "2025-03-07", 120)


def test_parse_list_layout_with_plain_text_cast() -> None:
    meta = parse_work_page(_LIST, URL, "TEST-002")
    assert meta is not None
    assert [a.name for a in meta.actors] == ["テスト花子", "テスト桜"]
    assert meta.release == "2025-03-07"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (_table(number="TEST-003"), FailureReason.NOT_FOUND),
        ("<html><head><title>404 Not Found</title></head><body></body></html>", FailureReason.NOT_FOUND),
        ("<html><body><h1>テスト</h1></body></html>", FailureReason.EMPTY_RESPONSE),
        ("", FailureReason.EMPTY_RESPONSE),
    ],
)
@pytest.mark.asyncio
async def test_unparsed_pages(text: str, reason: FailureReason) -> None:
    crawler, _ = _crawler(text)
    with pytest.raises(SourceError) as caught:
        await crawler.fetch(SearchQuery(number="TEST-002", content_type=ContentType.CENSORED))
    assert caught.value.reason is reason


@pytest.mark.asyncio
async def test_challenge_page_is_not_a_miss() -> None:
    crawler, _ = _crawler("<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>")
    with pytest.raises(SourceError) as caught:
        await crawler.fetch(SearchQuery(number="TEST-002"))
    assert caught.value.reason is not FailureReason.NOT_FOUND


@pytest.mark.asyncio
async def test_fetch_uses_canonical_url() -> None:
    crawler, client = _crawler(_table())
    meta = await crawler.fetch(SearchQuery(number="test-002"))
    assert meta is not None and meta.source_url == URL
    client.get_html.assert_awaited_once_with(URL)


def test_profile_and_accepted_numbers() -> None:
    profile = AvWikiDbCrawler.profile()
    assert profile.solver_only and profile.needs_browser and profile.persist_clearance
    assert profile.rescue_fields == frozenset({MetadataField.ACTORS})
    assert registry.get(SiteName.AVWIKIDB) is AvWikiDbCrawler
    assert str(SiteName.AVWIKIDB) in EMPTY_CAST_ONLY_SITES
    crawler = AvWikiDbCrawler(client=AsyncMock(spec=HttpClient))
    assert crawler.accepts(SearchQuery(number="TEST-002", content_type=ContentType.CENSORED))
    assert not crawler.accepts(SearchQuery(number="TEST-002", content_type=ContentType.UNCENSORED))
    assert page_url(BASE, "not a number") is None


def test_defaults() -> None:
    scraping = ScrapingConfig()
    rescue = [str(s) for s in scraping.rescue_routes[ContentType.CENSORED]]
    assert rescue[-1] == "avwikidb"
    site = scraping.site_config[SiteName.AVWIKIDB]
    assert (site.use_proxy, site.rate_limit, site.max_concurrency) == (False, pytest.approx(1 / 3), 1)


def test_saved_routes_pick_up_the_new_site() -> None:
    saved = ScrapingConfig.model_validate({"rescue_routes": {"censored": ["avwiki"]}})
    assert "avwikidb" in [str(s) for s in saved.rescue_routes[ContentType.CENSORED]]


@pytest.mark.asyncio
async def test_stored_page_can_be_reparsed_offline() -> None:
    assert "avwikidb" in SUPPORTED_SITES
    web = ReplayWebClient()
    web.use([StoredPage("GET", URL, URL, 200, "text/html; charset=utf-8", _table().encode())])
    try:
        meta: MediaMetadata | None = await AvWikiDbCrawler(HttpClient(web=web, source="avwikidb"))._scrape(URL)
    finally:
        await web.close()
    assert meta is not None and [a.name for a in meta.actors] == ["テスト花子", "テスト桜"]
