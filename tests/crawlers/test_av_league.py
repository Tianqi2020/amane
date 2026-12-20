"""av_league 演员来源 (av-league.com): 离线, 网络用假的 WebClient.

真实应答 (``fixtures/av_league/*.html.gz``, gzip; 2026-12-18 在用户电脑上直连 (不走代理)、不带 cookie, 用 curl 取, 请求间隔 3 秒以上;
为瘦身删去了内联样式 / 脚本与网友留言表, 其余原样): ``/search/search.php?k=葵つかさ`` (1 张卡片)、``?k=<不存在的名字>`` (200, 无卡片)、
``/actress/309.html`` (葵つかさ)、``/actress/8301.html`` (三上悠亜)、``/actress/99999999.html`` (真实应答是 410, 正文很短).
"""

from __future__ import annotations

import gzip
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.profile_order import PROFILE_ORDER
from amane.crawlers.actor.sites.av_league import AvLeagueActorCrawler, parse_actress_page, search_cards
from amane.crawlers.http import HttpClient
from amane.crawlers.site_roles import ACTOR_ONLY_SITES
from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.plugins.models import SourceCapability

FIXTURES = Path(__file__).parent / "fixtures" / "av_league"
BASE = "https://www.av-league.com"
SEARCH_AOI = f"{BASE}/search/search.php?k=%E8%91%B5%E3%81%A4%E3%81%8B%E3%81%95"
PAGE_309 = f"{BASE}/actress/309.html"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _web(pages: Mapping[str, str | RequestError]) -> tuple[AsyncMock, list[str]]:
    requested: list[str] = []

    async def get_text(url: str, **_: object) -> str:
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return web, requested


class TestProfile:
    def test_registered_and_ordered(self) -> None:
        assert AvLeagueActorCrawler in actor_registry.classes()
        assert actor_registry.get(SiteName.AV_LEAGUE) is AvLeagueActorCrawler
        assert PROFILE_ORDER.index(SiteName.AV_LEAGUE) > PROFILE_ORDER.index(SiteName.JAVDATABASE)
        assert SiteName.AV_LEAGUE in ACTOR_ONLY_SITES

    def test_capabilities(self) -> None:
        profile = AvLeagueActorCrawler.profile()
        assert profile.name == SiteName.AV_LEAGUE
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
        assert profile.genders == {ActorGender.FEMALE}
        assert AvLeagueActorCrawler.fill_only is False  # 独立生日来源: 参与多源表决, 不是只填空

    @pytest.mark.asyncio
    async def test_connectivity_probes_the_search_page(self) -> None:
        client = AsyncMock(spec=HttpClient)
        await AvLeagueActorCrawler(client).check_connectivity()
        assert client.check.await_args is not None
        assert client.check.await_args.args == (SEARCH_AOI,)


class TestParse:
    def test_search_cards(self) -> None:
        assert search_cards(_page("search_aoi_tsukasa")) == [("葵つかさ", "309")]
        assert search_cards(_page("search_no_result")) == []

    def test_full_profile(self) -> None:
        meta = parse_actress_page(_page("actress_309"), PAGE_309, "309")
        assert meta is not None
        assert meta.name == "葵つかさ" and meta.gender is ActorGender.FEMALE
        assert meta.birthday == "1990-08-14" and meta.birthplace == "大阪府"
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (163, 88, 58, 86, "E")
        assert meta.provider_ids == {"av_league": "309"} and meta.source_url == PAGE_309
        assert meta.aliases == [] and meta.film_numbers == []

    def test_second_profile(self) -> None:
        meta = parse_actress_page(_page("actress_8301"), f"{BASE}/actress/8301.html", "8301")
        assert meta is not None and meta.name == "三上悠亜"
        assert meta.birthday == "1993-08-16" and (meta.height, meta.bust, meta.cup) == (159, 84, "F")

    def test_unknown_values_and_partial_birthday_are_dropped(self) -> None:
        html = (
            '<div id="contents"><h1 id="j-prof">甲（こう）</h1><table>'
            "<tr><th>3サイズ</th><td>不明</td></tr><tr><th>身長</th><td>-</td></tr>"
            "<tr><th>生年月日</th><td>1990年</td></tr><tr><th>出身</th><td>不明</td></tr>"
            "<tr><th>別名</th><td>乙、丙</td></tr></table></div>"
        )
        meta = parse_actress_page(html, "u", "1")
        assert meta is not None and meta.name == "甲" and meta.aliases == ["乙", "丙"]
        assert meta.birthday is None and meta.birthplace is None
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (None,) * 5

    def test_not_an_actress_page_is_none(self) -> None:
        assert parse_actress_page(_page("actress_gone_410"), "u", "1") is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_search_then_page(self) -> None:
        web, requested = _web({SEARCH_AOI: _page("search_aoi_tsukasa"), PAGE_309: _page("actress_309")})
        meta = await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵つかさ")
        assert meta is not None and meta.birthday == "1990-08-14"
        assert requested == [SEARCH_AOI, PAGE_309]

    @pytest.mark.asyncio
    async def test_no_search_result_is_a_miss(self) -> None:
        url = f"{BASE}/search/search.php?k=%E3%81%AA%E3%81%84"
        web, requested = _web({url: _page("search_no_result")})
        assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("ない") is None
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_card_name_must_match_exactly(self) -> None:
        url = f"{BASE}/search/search.php?k=%E8%91%B5"
        web, requested = _web({url: _page("search_aoi_tsukasa")})  # 搜「葵」回来的卡片叫「葵つかさ」: 不是同名
        assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵") is None
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_same_name_twice_is_ambiguous(self) -> None:
        card = '<article class="l-box"><div class="l-name"><a href="/actress/{}.html">葵つかさ</a></div></article>'
        web, requested = _web({SEARCH_AOI: card.format(1) + card.format(2)})
        assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵つかさ") is None
        assert requested == [SEARCH_AOI]

    @pytest.mark.asyncio
    async def test_page_of_someone_else_is_rejected(self) -> None:
        web, _ = _web({SEARCH_AOI: _page("search_aoi_tsukasa"), PAGE_309: _page("actress_8301")})
        assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵つかさ") is None

    @pytest.mark.asyncio
    async def test_gone_410_and_404_are_misses_not_failures(self) -> None:
        for status in (410, 404):
            web, _ = _web({SEARCH_AOI: _page("search_aoi_tsukasa"), PAGE_309: _error(PAGE_309, status)})
            assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵つかさ") is None

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        web, _ = _web({SEARCH_AOI: _error(SEARCH_AOI, 503)})
        with pytest.raises(RequestError):
            await AvLeagueActorCrawler(HttpClient(web=web)).fetch("葵つかさ")

    @pytest.mark.asyncio
    async def test_block_page_429_is_a_rate_limit_not_a_miss_and_cools_the_gate(self) -> None:
        """站点自己的封锁页 (429, 没有 Retry-After): 不当「站内没有」, 门进入冷却, 冷却期内的请求不再发出."""
        web, requested = _web({SEARCH_AOI: _error(SEARCH_AOI, 429)})
        crawler = AvLeagueActorCrawler(HttpClient(web=web))
        with pytest.raises(RequestError) as first:
            await crawler.fetch("葵つかさ")
        assert first.value.http_status == 429
        with pytest.raises(SourceError) as second:
            await crawler.fetch("葵つかさ")
        assert second.value.reason is FailureReason.RATE_LIMITED
        assert requested == [SEARCH_AOI]  # 第二次没有请求站点

    @pytest.mark.asyncio
    async def test_challenge_page_is_a_failure_not_a_miss_and_cools_the_gate(self) -> None:
        """200 应答的「One moment, please...」质询页 (部分出口会被质询): 不当「站内没有」, 失败带限速原因, 门冷却, 冷却期内不再请求."""
        challenge = "<html><head><title>One moment, please...</title></head><body>Please wait while your request is being verified...</body></html>"
        web, requested = _web({SEARCH_AOI: challenge})
        crawler = AvLeagueActorCrawler(HttpClient(web=web))
        with pytest.raises(SourceError) as first:
            await crawler.fetch("葵つかさ")
        assert first.value.reason is FailureReason.RATE_LIMITED and first.value.detail == "challenge_page"
        with pytest.raises(SourceError) as second:
            await crawler.fetch("葵つかさ")
        assert second.value.reason is FailureReason.RATE_LIMITED
        assert requested == [SEARCH_AOI]

    def test_challenge_detection_ignores_real_pages(self) -> None:
        from amane.crawlers.actor.sites.av_league import is_challenge_page

        assert is_challenge_page("<title>One moment, please...</title>")
        assert not is_challenge_page(_page("search_aoi_tsukasa")) and not is_challenge_page(_page("search_no_result"))
        assert not is_challenge_page(_page("actress_309"))
        # 真页面正文恰好含这句话也不算质询
        assert not is_challenge_page('<article class="l-box">One moment, please</article>')

    @pytest.mark.asyncio
    async def test_latin_name_sends_nothing(self) -> None:
        web, requested = _web({})
        assert await AvLeagueActorCrawler(HttpClient(web=web)).fetch("Tsukasa Aoi") is None
        assert requested == []
