"""javten 兜底来源: 页面按网页存档里的结构构造, 内容是编的."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from amane.config.manager import ColdSettings, ConfigManager, CornerWindowConfig, HotSettings, ScrapingConfig
from amane.crawlers import registry
from amane.crawlers.http import collect_details
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.javten import JavtenCrawler
from amane.enums import MetadataField, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

_BASE = "https://javten.com"
_SEARCH = f"{_BASE}/ja/jav/search?kw=NSPS-817"
_DETAIL_URL = f"{_BASE}/ja/jav/video/76434/NSPS-817"


def _item(label: str, value: str) -> str:
    return (
        f'<div class="detail-item"><div class="detail-label">{label}</div><div class="detail-value">{value}</div></div>'
    )


def _detail(number: str = "NSPS-817", actors: str = "-----") -> str:
    """网页存档里详情页的结构 (只留用到的部分, 内容是编的)."""
    info = "".join(
        (
            _item("DVD ID", number),
            _item("配信ID", "-----"),
            _item("収録時間", "120 Min"),
            _item("発売日", "2019-07-05"),
            _item("出演者", actors),
            _item("レーベル", "-----"),
            _item("メーカー", '<a href="https://javten.com/ja/jav/maker/1/x">メーカー甲(MAKER)</a>'),
        )
    )
    return f"""<html><head><link rel="canonical" href="{_BASE}/ja/jav/video/76434/{number}" /></head><body>
<h1 class="card-title fc2-id">{number}</h1><h1 class="card-text fc2-title">題名テスト</h1>
<div class="card-body p-0">{info}</div><div class="card-body p-0">{info}</div></body></html>"""


def _card(number: str, inner: int, lang: str = "ja") -> str:
    return f'<div class="card-body"><h4 class="card-title">{number}</h4><a href="{_BASE}/{lang}/jav/video/{inner}/{number}" class="stretched-link">もっと...</a></div>'


_ACTORS = '<a href="/a/1">山田花子(Hanako Yamada)</a>&nbsp;&nbsp;<a href="/a/2">佐藤愛</a>'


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


def test_old_solver_only_default_is_dropped_on_load_but_a_later_choice_is_kept(tmp_path: Path) -> None:
    """升级: 与旧默认完全一样的后端链改回默认; 用户改过的不动; 之后自己再选只用 solver 要记得住."""

    def backends(hot: HotSettings) -> list[str]:
        return [str(b) for b in hot.scraping.site_config[SiteName.JAVTEN].browser_backend]

    def load(entry: list[str]) -> list[str]:
        return backends(HotSettings.load_lenient({"scraping": {"site_config": {"javten": {"browser_backend": entry}}}}))

    assert load(["solver"]) == []
    assert load(["solver", "camoufox"]) == ["solver", "camoufox"]
    assert load(["patchright"]) == ["patchright"]

    cold = ColdSettings(data_dir=tmp_path)
    manager = ConfigManager.with_cold(cold)
    manager.update({"scraping": {"site_config": {"javten": {"browser_backend": ["solver"]}}}})
    assert backends(ConfigManager.with_cold(cold).hot) == ["solver"]


def test_saved_corner_window_sites_get_javten_once() -> None:
    def sites(corner: dict[str, object]) -> list[str]:
        return HotSettings.load_lenient(
            {"network": {"browser": {"corner_window": corner}}}
        ).network.browser.corner_window.sites

    assert sites({"sites": ["javlibrary", "javdb"]}) == ["javlibrary", "javdb", "javten"]
    assert sites({"sites": ["javdb"]}) == ["javdb"]  # 用户把 javlibrary 去掉了: 不替他加
    assert sites({"sites": ["javlibrary"], "sites_seen": ["javlibrary", "javten"]}) == ["javlibrary"]  # 删过的不加回


def test_registration_and_defaults() -> None:
    assert registry.get(SiteName.JAVTEN) is JavtenCrawler
    profile = JavtenCrawler.profile()
    assert profile.needs_browser and not profile.solver_only
    assert profile.traits == {SourceTrait.RESCUE}
    assert profile.rescue_fields == {MetadataField.ACTORS}
    scraping = ScrapingConfig()
    route = scraping.rescue_routes[ContentType.CENSORED]
    # (fork) javten 在补救路线末段; 之后加的 avwikidb 只在名单为空时补演员, 追加在它后面
    assert route[-2:] == [SiteName.JAVTEN, SiteName.AVWIKIDB]
    config = scraping.site_config[SiteName.JAVTEN]
    assert config.proxy is None
    assert (config.rate_limit, config.jitter_seconds, config.max_concurrency) == (0.2, 2, 1)  # (fork) 节奏同 javlibrary
    assert config.browser_backend == scraping.site_config[SiteName.JAVLIBRARY].browser_backend == []
    assert "javten" in CornerWindowConfig().sites


@pytest.mark.asyncio
async def test_single_hit_lands_on_detail_and_page_is_reused() -> None:
    crawler, client = _crawler({_SEARCH: _detail(actors=_ACTORS)})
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
    assert meta.publisher is None
    assert [a.name for a in meta.actors] == ["山田花子", "佐藤愛"]


@pytest.mark.asyncio
async def test_result_list_then_detail_without_actors() -> None:
    listing = _card("NSPS-81", 1) + _card("NSPS-817", 76434, "tw")
    listing += '<a href="https://evil.example/ja/jav/video/2/NSPS-817">z</a>'
    crawler, _ = _crawler({_SEARCH: listing, _DETAIL_URL: _detail()})
    url = await crawler._search(SearchQuery(number="NSPS-817"))
    assert url is not None and url == _DETAIL_URL
    meta = await crawler._scrape(url)
    assert meta is not None and meta.actors == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "echo",
    [
        "<title>NSPS-817 の検索結果</title>",
        "<h1>検索: NSPS-817</h1>",
        '<input type="search" name="kw" value="nsps-817" />',
    ],
)
async def test_result_page_with_only_other_numbers_is_a_miss(echo: str) -> None:
    crawler, _ = _crawler({_SEARCH: echo + _card("NSPS-81", 1)})
    assert await crawler._search(SearchQuery(number="NSPS-817")) is None


@pytest.mark.asyncio
async def test_home_page_with_recommended_cards_is_not_a_miss() -> None:
    home = '<title>JAVten</title><input type="search" name="kw" value="" />' + _card("NSPS-8170", 3)
    crawler, _ = _crawler({_SEARCH: home + _card("ABC-001", 2)})
    with pytest.raises(SourceError) as caught:
        await crawler._search(SearchQuery(number="NSPS-817"))
    assert caught.value.reason is FailureReason.PARSE_ERROR


class _MissingSearch(_Client):
    async def get_html(self, url: str, **_: Any) -> str:
        failure = RequestFailure(kind=FailureKind.HTTP_STATUS, message="404", status=404, body=b"<h1>404</h1>")
        raise RequestError(url, failure)


@pytest.mark.asyncio
async def test_search_404_is_unrecognized_and_keeps_the_page() -> None:
    crawler, _ = _crawler({})
    crawler.client = _MissingSearch({})  # type: ignore[assignment]
    with collect_details() as collected, pytest.raises(SourceError) as caught:
        await crawler._search(SearchQuery(number="NSPS-817"))
    assert caught.value.reason is FailureReason.PARSE_ERROR
    assert caught.value.detail == "检索页认不出"
    assert [(page.http_status, page.body) for page in collected.pages] == [(404, b"<h1>404</h1>")]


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
        _detail("ABC-001"),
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
