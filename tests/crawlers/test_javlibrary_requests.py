"""JavLibrary 每部片的请求次数: 检索直接跳到详情页时不再请求第二次; 浏览器通道里带凭证的直连与外层是同一个许可."""

from __future__ import annotations

from typing import Any

import pytest

from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.javlibrary import JavLibraryCrawler
from amane.net.errors import FailureReason, SourceError
from amane.net.http import RateLimiters, WebClient

_DETAIL = """<html><head><link rel="canonical" href="/cn/?v=javme4jety"/></head><body>
<div id="video_id"><table><tr><td class="text">FKE-961</td></tr></table></div>
<h3 class="post-title text"><a>FKE-961 title</a></h3>
<div id="video_date"><table><tr><td class="text">2021-10-01</td></tr></table></div>
<div id="video_favorite_edit"></div></body></html>"""


class _Client:
    def __init__(self) -> None:
        self.gets: list[str] = []

    async def get_html(self, url: str, **_: Any) -> str:
        self.gets.append(url)
        return _DETAIL


@pytest.mark.asyncio
async def test_single_hit_search_page_is_reused_for_the_detail() -> None:
    crawler = JavLibraryCrawler.__new__(JavLibraryCrawler)
    crawler.client = _Client()  # type: ignore[assignment]
    crawler.base_url = "https://www.javlibrary.com"  # type: ignore[misc]
    urls = await crawler._search_all(SearchQuery(number="FKE-961"))
    assert len(urls) == 1
    meta = await crawler._scrape(urls[0])
    assert meta is not None and meta.number == "FKE-961"
    assert len(crawler.client.gets) == 1  # type: ignore[attr-defined]  # 检索 1 次就够, 详情页不再请求


@pytest.mark.asyncio
async def test_paid_permit_makes_the_inner_acquire_free_once() -> None:
    client = WebClient(limiters=RateLimiters(default_rate=1000))
    calls = 0

    class Counting:
        async def acquire(self) -> None:
            nonlocal calls
            calls += 1

    client._limiters.get = lambda _host, **_kw: Counting()  # type: ignore[method-assign,assignment]
    await client.acquire("https://www.javlibrary.com/a")  # 外层: 付
    with client.paid_permit():
        await client.acquire("https://www.javlibrary.com/a")  # 通道里带凭证的直连: 免付 (同一个页面)
        await client.acquire("https://www.javlibrary.com/a")  # 第二次起照付
    assert calls == 2
    await client.close()


def _crawler(page: str) -> JavLibraryCrawler:
    client = _Client()

    async def get_html(url: str, **_: Any) -> str:
        return page

    client.get_html = get_html  # type: ignore[method-assign]
    crawler = JavLibraryCrawler.__new__(JavLibraryCrawler)
    crawler.client = client  # type: ignore[assignment]
    crawler.base_url = "https://www.javlibrary.com"  # type: ignore[misc]
    return crawler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        "",
        "<html><body><div id='header'></div>",  # 半截页
        "<html><body>Database error</body></html>",
        "<html><body><div id='video_id'><table><tr><td class='text'>ZZZ-001</td></tr></table></div>",  # 详情页只到一半
    ],
)
async def test_broken_search_page_is_a_failure_not_a_miss(page: str) -> None:
    with pytest.raises(SourceError) as info:
        await _crawler(page)._search_all(SearchQuery("ZZZ-001"))
    assert info.value.reason is FailureReason.EMPTY_RESPONSE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        '<div class="videothumblist"><div class="videos"></div></div><p><em>搜寻没有结果。</em></p>',
        '<link rel="canonical" href="?v=other"><div id="video_id"><table><tr><td class="text">ZZZ-999</td></tr></table></div>',
    ],
)
async def test_explicit_no_result_is_a_miss(page: str) -> None:
    assert await _crawler(page)._search_all(SearchQuery("ZZZ-001")) == []
