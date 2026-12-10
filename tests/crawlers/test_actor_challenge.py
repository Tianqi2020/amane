"""演员来源与影片来源走同一套过盾: 遇盾升级浏览器后端, profile 声明的年龄 cookie 随请求带上."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import SiteConfig
from amane.crawlers.actor.sites.minnano import MinnanoActorCrawler
from amane.crawlers.base import CrawlerProfile
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName, SiteName
from amane.net.challenge import ChallengeMemory
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure

_HIT_PAGE = (
    '<html><head><link rel="canonical" href="https://www.minnano-av.com/actress1.html"/></head>'
    '<body><div class="act-profile"><h2>名前</h2></div></body></html>'
)


def _challenge_error(url: str) -> RequestError:
    return RequestError(
        url,
        RequestFailure(
            kind=FailureKind.HTTP_STATUS,
            status=403,
            message="HTTP 403",
            body=b"<script>window._cf_chl_opt={cvId:'3'}</script>",
            reason=FailureReason.CLOUDFLARE_CHALLENGE,
        ),
    )


def _browser() -> Any:
    browser = AsyncMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.SOLVER,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.get_page.return_value = (_HIT_PAGE, None)
    return browser


async def _actor_crawler(web: Any, browser: Any) -> MinnanoActorCrawler:
    http = HttpClient(web=web, browser=browser, browser_required=ChallengeMemory())
    factory = CrawlerFactory(http, site_configs={SiteName.MINNANO: SiteConfig()})
    crawler = await factory.get_actor(SiteName.MINNANO)
    assert isinstance(crawler, MinnanoActorCrawler)
    return crawler


@pytest.mark.asyncio
async def test_actor_source_escalates_to_browser_on_challenge() -> None:
    web = AsyncMock()
    web.get_text.side_effect = lambda url, **_: (_ for _ in ()).throw(_challenge_error(url))
    browser = _browser()
    crawler = await _actor_crawler(web, browser)

    url = await crawler._search("栗畑なずな")

    assert url == "https://www.minnano-av.com/actress1.html"
    browser.get_page.assert_awaited()
    # 年龄确认 cookie (profile 预置) 随浏览器请求一起带上.
    assert browser.get_page.await_args.kwargs["cookies"] == {"age_verified": "1"}


@pytest.mark.asyncio
async def test_actor_profile_needs_browser_goes_straight_to_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    original = MinnanoActorCrawler.profile.__func__  # type: ignore[attr-defined]

    def declared(cls: type[MinnanoActorCrawler]) -> CrawlerProfile:
        profile = original(cls)
        profile.needs_browser = True
        return profile

    monkeypatch.setattr(MinnanoActorCrawler, "profile", classmethod(declared))
    web = AsyncMock()
    browser = _browser()
    crawler = await _actor_crawler(web, browser)

    assert await crawler._search("x") == "https://www.minnano-av.com/actress1.html"
    web.get_text.assert_not_awaited()
