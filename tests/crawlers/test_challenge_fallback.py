"""(fork) 取网页的站遇 Cloudflare 质询: 能转的转浏览器 / 过盾, 转不了的按取页失败, 都不当成「没有结果」. 不发真实请求."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.crawlers.actor.sites.wikipedia import WikipediaActorCrawler
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.aurora import AuroraCrawler
from amane.crawlers.sites.giga import GigaCrawler
from amane.crawlers.sites.heyzo import HeyzoCrawler
from amane.crawlers.sites.jav321 import Jav321Crawler
from amane.crawlers.sites.mousouzoku import MousouzokuCrawler
from amane.crawlers.sites.sod_select import SodSelectCrawler
from amane.crawlers.sites.surugaya import SurugayaCrawler, parse_search
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

URL = "https://example.com/item"
CHALLENGE_PAGE = (
    "<html><head><title>Just a moment...</title></head><body>window._cf_chl_opt={}; cloudflare</body></html>"
)
RENDERED = '<html><body><section class="sect-main sect-404">rendered 年齢認証</section></body></html>'  # mousouzoku 认作 404 页


def _challenged() -> RequestError:
    failure = RequestFailure(
        kind=FailureKind.HTTP_STATUS, status=403, message="challenge", reason=FailureReason.CLOUDFLARE_CHALLENGE
    )
    return RequestError(URL, failure)


def _web() -> AsyncMock:
    web = AsyncMock()
    web.exit_router = None
    web.get_text.side_effect = _challenged()
    web.post_text.side_effect = _challenged()
    web.request.side_effect = _challenged()
    return web


def _browser(page: str = RENDERED) -> MagicMock:
    browser = MagicMock()
    browser.has_usable_backend.return_value = True
    browser.paused.return_value = False
    browser.get_page = AsyncMock(return_value=(page, None))
    return browser


def _rendered_urls(browser: MagicMock) -> list[str]:
    return [call.args[0] for call in browser.get_page.await_args_list]


@pytest.mark.parametrize(
    ("make", "fetch"),
    [
        pytest.param(AuroraCrawler, lambda c: c._get_html(URL), id="aurora"),
        pytest.param(HeyzoCrawler, lambda c: c._load(URL), id="heyzo"),
        pytest.param(SodSelectCrawler, lambda c: c._listing("START-001"), id="sod_select 检索"),
        pytest.param(SodSelectCrawler, lambda c: c._match(["1"], ("START", 1)), id="sod_select 核对"),
        pytest.param(SodSelectCrawler, lambda c: c._scrape(URL), id="sod_select 详情"),
        pytest.param(MousouzokuCrawler, lambda c: c._scrape(URL), id="mousouzoku"),
        pytest.param(
            WikipediaActorCrawler, lambda c: c._fetch_wiki_page({"jawiki": {"title": "女優"}}), id="wikipedia"
        ),
    ],
)
@pytest.mark.asyncio
async def test_challenge_moves_to_browser(make, fetch) -> None:
    browser = _browser()
    crawler = make(HttpClient(web=_web(), browser=browser))
    await fetch(crawler)
    assert _rendered_urls(browser), "质询后应经浏览器后端取页"


@pytest.mark.parametrize(
    ("make", "fetch"),
    [
        pytest.param(AuroraCrawler, lambda c: c._get_html(URL), id="aurora"),
        pytest.param(HeyzoCrawler, lambda c: c._load(URL), id="heyzo"),
        pytest.param(SodSelectCrawler, lambda c: c._listing("START-001"), id="sod_select"),
        pytest.param(MousouzokuCrawler, lambda c: c._scrape(URL), id="mousouzoku"),
        pytest.param(
            WikipediaActorCrawler, lambda c: c._fetch_wiki_page({"jawiki": {"title": "女優"}}), id="wikipedia"
        ),
        pytest.param(SurugayaCrawler, lambda c: c._get(URL), id="surugaya 检索"),
        pytest.param(Jav321Crawler, lambda c: c.client.post_html(URL, data={"sn": "A-1"}), id="jav321 POST"),
        pytest.param(GigaCrawler, lambda c: c._get_html(URL), id="giga 入口"),
    ],
)
@pytest.mark.asyncio
async def test_challenge_without_browser_is_a_failure(make, fetch) -> None:
    crawler = make(HttpClient(web=_web()))
    with pytest.raises(SourceError) as caught:
        await fetch(crawler)
    assert caught.value.reason is FailureReason.CLOUDFLARE_CHALLENGE


@pytest.mark.parametrize(
    ("make", "fetch"),
    [
        pytest.param(SurugayaCrawler, lambda c: c._get(URL), id="surugaya 检索"),
        pytest.param(Jav321Crawler, lambda c: c.client.post_html(URL, data={"sn": "A-1"}), id="jav321 POST"),
        pytest.param(GigaCrawler, lambda c: c._get_html(URL), id="giga 入口"),
    ],
)
@pytest.mark.asyncio
async def test_direct_only_requests_never_use_browser(make, fetch) -> None:
    browser = _browser()
    crawler = make(HttpClient(web=_web(), browser=browser))
    with pytest.raises(SourceError) as caught:
        await fetch(crawler)
    assert caught.value.reason is FailureReason.CLOUDFLARE_CHALLENGE
    assert not _rendered_urls(browser)


@pytest.mark.asyncio
async def test_mousouzoku_challenge_page_with_200_is_not_a_miss() -> None:
    web = _web()
    web.request.side_effect = None
    web.request.return_value = SimpleNamespace(
        status_code=200, text=CHALLENGE_PAGE, content=CHALLENGE_PAGE.encode(), url=URL, headers={}
    )
    with pytest.raises(SourceError) as caught:
        await MousouzokuCrawler(HttpClient(web=web))._scrape(URL)
    assert caught.value.reason is FailureReason.CLOUDFLARE_CHALLENGE

    browser = _browser()
    await MousouzokuCrawler(HttpClient(web=web, browser=browser))._scrape(URL)
    assert _rendered_urls(browser) == [URL]


@pytest.mark.asyncio
async def test_rendered_challenge_page_is_a_failure() -> None:
    crawler = HeyzoCrawler(HttpClient(web=_web(), browser=_browser(CHALLENGE_PAGE)))
    with pytest.raises(SourceError) as caught:
        await crawler._load(URL)
    assert caught.value.reason is FailureReason.CLOUDFLARE_CHALLENGE


@pytest.mark.asyncio
async def test_age_check_is_only_off_when_asked() -> None:
    web = _web()
    web.get_text.side_effect = None
    web.get_text.return_value = RENDERED
    client = HttpClient(web=web)
    assert await client.get_html(URL, age_check=False) == RENDERED
    with pytest.raises(SourceError) as caught:
        await client.get_html(URL)
    assert caught.value.reason is FailureReason.AGE_VERIFICATION


def test_surugaya_hidden_results_are_not_zero_hits() -> None:
    page = "<div class='hit'>該当件数：0件</div><h3>セーフサーチによって19件の商品が除外されています</h3>"
    with pytest.raises(SourceError) as caught:
        parse_search(page)
    assert caught.value.reason is FailureReason.AGE_VERIFICATION


@pytest.mark.asyncio
async def test_mousouzoku_rendered_404_page_is_a_miss() -> None:
    crawler = MousouzokuCrawler(HttpClient(web=_web(), browser=_browser()))
    assert await crawler._scrape(URL) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        pytest.param("<html><head><title>AVメガサイト</title></head><body></body></html>", id="残页"),
        pytest.param("<html><head><title>18歳以上ですか?</title></head><body>年齢認証</body></html>", id="年龄页"),
    ],
)
async def test_mousouzoku_rendered_page_without_title_is_retryable(page: str) -> None:
    crawler = MousouzokuCrawler(HttpClient(web=_web(), browser=_browser(page)))
    with pytest.raises(SourceError) as caught:
        await crawler._scrape(URL)
    assert caught.value.reason is FailureReason.PARSE_ERROR
