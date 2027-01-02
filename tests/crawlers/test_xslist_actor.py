"""(fork) XsList 演员来源.

``fixtures/xslist/`` 是经浏览器后端取到的真实页面 (演员页去掉了脚本); 其余页面是按同样结构手写的变体. 网络一律用假客户端, 不联网.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from amane.config import SiteConfig
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.base import ActorCrawler
from amane.crawlers.actor.profile_order import PROFILE_ORDER
from amane.crawlers.actor.sites.xslist import XsListActorCrawler, page_names, parse_model
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender, BrowserBackendName, SiteName
from amane.net.browser import BrowserPool
from amane.net.connectivity import ConnectivityStatus
from amane.net.errors import (
    BROWSER_PAUSED_DETAIL,
    FailureKind,
    FailureReason,
    RequestError,
    RequestFailure,
    SourceError,
)
from amane.plugins.models import SourceCapability

FIXTURES = Path(__file__).parent / "fixtures" / "xslist"
BASE = "https://xslist.org"
MODEL_URL = f"{BASE}/en/model/116.html"


def _page(name: str) -> str:
    return (FIXTURES / f"{name}.html").read_text(encoding="utf-8")


def _search_url(name: str) -> str:
    return f"{BASE}/search?query={quote(name, safe='')}&lg=en"


def _crawler(text: str) -> tuple[XsListActorCrawler, AsyncMock]:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = text
    client.access_gate.return_value = (None, False)  # 没有停用 / 熔断
    return XsListActorCrawler(client=client), client


def _results(*titles: str) -> str:
    items = "".join(
        f'<li class="clearfix"><h3><a title="{title}" href="{BASE}/en/model/{i}.html">{title}</a></h3></li>'
        for i, title in enumerate(titles, start=1)
    )
    return f'<html><body><ul class="r">{items}</ul></body></html>'


def _model(
    *,
    heading: str = " (テスト花子/Age 25) ",
    profile: str = "Born: n/a<br />Measurements: n/a<br />Cup Size: n/a<br />Nationality: n/a<br />",
    biography: str = "No biography is available yet",
    rows: str = "",
    image: str = "",
    footer: str = '<div id="footer">Xslist.org</div>',
) -> str:
    return (
        f'<html><body><h1><span itemprop="name">Hanako Test</span>{heading}</h1>{image}'
        f"<h2>Hanako Test Profile:</h2> <p> {profile}</p> <p>Biography:<br /> {biography}</p>"
        f'<table id="movices"><thead><tr><th>DVD ID</th><th>Title</th><th>Release Date</th></tr></thead>'
        f"<tbody>{rows}</tbody></table>{footer}</body></html>"
    )


def test_profile_is_browser_rendered_actor_profile_source() -> None:
    profile = XsListActorCrawler.profile()
    assert profile.needs_browser is True
    assert profile.solver_only is False  # 连接方式同 javlibrary (R-57)
    assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
    assert profile.genders == {ActorGender.FEMALE}
    assert XsListActorCrawler.accepts_known_url is True
    assert actor_registry.get(SiteName.XSLIST) is XsListActorCrawler
    assert PROFILE_ORDER.index(SiteName.XSLIST) == PROFILE_ORDER.index(SiteName.SOUGOUWIKI) + 1


class TestParseModel:
    def test_real_page(self) -> None:
        meta = parse_model(_page("model_116"), MODEL_URL)
        assert meta is not None
        assert meta.name == "今永さな"
        assert meta.aliases == []
        assert meta.gender is ActorGender.FEMALE
        assert meta.birthday == "1996-02-08"
        assert meta.birthplace is None
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (164, 89, 58, 88, "G")
        assert meta.overview is None
        assert meta.image_urls == [f"{BASE}/kojav/model2/0/116.jpg"]
        assert meta.provider_ids == {"xslist": "116"}
        assert meta.source_url == MODEL_URL
        assert meta.film_numbers[:2] == ["HRV-061", "HRV-053"]
        assert len(meta.film_numbers) == len(set(meta.film_numbers))
        assert meta.film_titles == []
        assert meta.films_oldest is not None and meta.films_oldest <= "2019-02-21"
        assert meta.films_complete is False
        assert meta.fetched_at is not None

    def test_page_names_keeps_also_known_as(self) -> None:
        names = page_names(_page("model_116"))
        assert names[:2] == ["今永さな", "Sana Imanaga"]
        assert {"松永さな", "桜井ゆかり", "Sana Matsunaga"} <= set(names)

    def test_unknown_values_are_empty(self) -> None:
        meta = parse_model(_model(), MODEL_URL)
        assert meta is not None
        assert meta.name == "テスト花子"
        assert (meta.birthday, meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (None,) * 6
        assert meta.overview is None
        assert meta.image_urls == []
        assert meta.film_numbers == [] and meta.films_oldest is None

    def test_invalid_birthday_and_partial_measurements(self) -> None:
        profile = "Born: February 30, 1996<br />Measurements: B89 / Wn/a / H88<br />Cup Size: dd Cup<br />"
        meta = parse_model(_model(profile=profile), MODEL_URL)
        assert meta is not None
        assert meta.birthday is None
        assert (meta.bust, meta.hip, meta.cup) == (89, 88, "DD")
        assert meta.waist is None

    def test_romaji_when_no_japanese_name(self) -> None:
        meta = parse_model(_model(heading=" (Age 25) "), MODEL_URL)
        assert meta is not None and meta.name == "Hanako Test"

    def test_biography(self) -> None:
        meta = parse_model(_model(biography="Born in Nagano.<br />Debuted in 2016."), MODEL_URL)
        assert meta is not None and meta.overview is not None
        assert "Born in Nagano." in meta.overview and "Debuted in 2016." in meta.overview
        assert not meta.overview.startswith("Biography")

    def test_works_skip_unknown_number_and_placeholder_image(self) -> None:
        rows = (
            "<tr><td><strong>n/a</strong></td><td>First</td><td>01/02/2015</td></tr>"
            "<tr><td><strong>abc-001</strong></td><td>Second</td><td>03/04/2016</td></tr>"
            "<tr><td><strong>ABC-001</strong></td><td>Second</td><td>n/a</td></tr>"
        )
        image = f'<img class="profile_img" itemprop="image" src="{BASE}/assets/images/anonymous2.png" />'
        meta = parse_model(_model(rows=rows, image=image), MODEL_URL)
        assert meta is not None
        assert meta.film_numbers == ["ABC-001"]
        assert meta.film_titles == []
        assert meta.films_oldest == "2015-01-02"
        assert meta.image_urls == []

    @pytest.mark.parametrize("cut_at", ["<h2", '<table id="movices"', '<div id="footer"'])
    def test_truncated_model_page_is_not_a_model_page(self, cut_at: str) -> None:
        """``h1`` 之后被截断的半截页: 缺 ``Profile:`` 小节或页脚."""
        text = _page("model_116")
        cut = text[: text.index(cut_at)]
        assert "</h1>" in cut
        assert parse_model(cut, MODEL_URL) is None

    def test_page_without_works_table_has_no_works(self) -> None:
        text = _page("model_116")
        begin = text.index('<table id="movices"')
        end = text.index("</table>", begin) + len("</table>")
        meta = parse_model(text[:begin] + text[end:], MODEL_URL)
        assert meta is not None
        assert meta.name == "今永さな"
        assert meta.film_numbers == [] and meta.films_oldest is None

    def test_not_a_model_page(self) -> None:
        assert parse_model(_page("search_none"), MODEL_URL) is None
        assert page_names(_page("search_none")) == []


class TestSearch:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["今永さな", "Sana Imanaga", "sana imanaga"])
    async def test_single_match(self, name: str) -> None:
        crawler, client = _crawler(_page("search_one"))
        assert await crawler._search(name) == MODEL_URL
        client.get_html.assert_awaited_once_with(_search_url(name))

    @pytest.mark.asyncio
    async def test_substring_matches_are_not_the_same_name(self) -> None:
        crawler, _ = _crawler(_page("search_multi"))
        assert await crawler._search("あおい") is None

    @pytest.mark.asyncio
    async def test_picks_the_only_same_name_among_many(self) -> None:
        crawler, _ = _crawler(_page("search_multi"))
        assert await crawler._search("あおいれな") == f"{BASE}/en/model/61.html"

    @pytest.mark.asyncio
    async def test_several_same_names_are_not_guessed(self) -> None:
        crawler, _ = _crawler(_results("Aoi A - あおい", "Aoi B - あおい"))
        assert await crawler._search("あおい") is None

    @pytest.mark.asyncio
    async def test_no_result(self) -> None:
        crawler, _ = _crawler(_page("search_none"))
        assert await crawler.fetch("存在しない") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            ("<html><body><div id='content'>", FailureReason.EMPTY_RESPONSE),
            ("", FailureReason.EMPTY_RESPONSE),
            ("<script>window._cf_chl_opt={}</script>", FailureReason.CLOUDFLARE_CHALLENGE),
        ],
    )
    async def test_broken_page_is_a_failure(self, text: str, reason: FailureReason) -> None:
        crawler, _ = _crawler(text)
        with pytest.raises(SourceError) as caught:
            await crawler._search("今永さな")
        assert caught.value.reason is reason


class TestScrape:
    @pytest.mark.asyncio
    async def test_truncated_page_is_a_failure(self) -> None:
        text = _page("model_116")
        crawler, _ = _crawler(text[: text.index('<div id="footer"')])
        with pytest.raises(SourceError) as caught:
            await crawler._scrape(MODEL_URL)
        assert caught.value.reason is FailureReason.EMPTY_RESPONSE

    @pytest.mark.asyncio
    async def test_scrape_real_page(self) -> None:
        crawler, client = _crawler(_page("model_116"))
        meta = await crawler.fetch_known(MODEL_URL)
        assert meta is not None and meta.name == "今永さな"
        client.get_html.assert_awaited_once_with(MODEL_URL)

    @pytest.mark.asyncio
    async def test_non_model_page_is_a_failure(self) -> None:
        crawler, _ = _crawler(_page("search_none"))
        with pytest.raises(SourceError):
            await crawler._scrape(MODEL_URL)


# --- solver_only 机制 (xslist 已不声明它, 这里改声明来测): 没配 solver、导入了 clearance、来源暂停、连通性检查、直接请求方法 ---


class _RecordingWeb:
    """WebClient 替身: 记下每一次出站调用 (``post_json`` 也是 solver 服务端点用的通道, 其余是直连)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def acquire(self, url: str) -> None:
        return None

    async def request(self, method: str, url: str, **_: Any) -> Any:
        self.calls.append("request")
        return SimpleNamespace(headers={}, status_code=200, text="", content=b"", url=url)

    async def get_text(self, url: str, **_: Any) -> str:
        self.calls.append("get_text")
        return ""

    async def post_text(self, url: str, **_: Any) -> str:
        self.calls.append("post_text")
        return "<html>ok</html>"

    async def get_json(self, url: str, **_: Any) -> Any:
        self.calls.append("get_json")
        return {}

    async def get_bytes(self, url: str, **_: Any) -> bytes:
        self.calls.append("get_bytes")
        return b""

    async def post_json(self, url: str, **_: Any) -> Any:
        self.calls.append("post_json")
        return {}

    async def download(self, url: str, dest: Path) -> bool:
        self.calls.append("download")
        return True


class _SolverStub:
    def __init__(self, result: tuple[str | None, RequestFailure | None]) -> None:
        self.result = result
        self.calls = 0

    async def get_page(self, url: str, **_: Any) -> tuple[str | None, RequestFailure | None]:
        self.calls += 1
        return self.result

    async def close(self) -> None:
        return None


async def _pooled_crawler(
    monkeypatch: pytest.MonkeyPatch,
    *,
    solver_url: str = "http://solver.test:8191",
    result: tuple[str | None, RequestFailure | None] = ("<html>ok</html>", None),
    config: SiteConfig | None = None,
    **pool_options: Any,
) -> tuple[ActorCrawler, _RecordingWeb, _SolverStub, AsyncMock]:
    """真实的工厂与 ``BrowserPool``; 返回 (爬虫, 通道替身, solver 后端替身, 普通直连 ``_direct_html`` 的替身).
    爬虫改成声明 ``solver_only`` (xslist 现在不声明, 拿它测这套机制)."""
    gated = dataclasses.replace(XsListActorCrawler.profile(), solver_only=True)
    monkeypatch.setattr(XsListActorCrawler, "profile", classmethod(lambda cls: gated))
    web = _RecordingWeb()
    pool = BrowserPool(
        default_backends=[],
        solver_url=solver_url,
        proxy=None,
        web_client=web,  # type: ignore[arg-type]
        timeout_ms=1000,
        **pool_options,
    )
    solver = _SolverStub(result)
    monkeypatch.setattr(pool, "_create", lambda name: {BrowserBackendName.SOLVER: solver}[name])
    direct = AsyncMock(return_value="<html>direct</html>")
    monkeypatch.setattr(HttpClient, "_direct_html", direct)
    configs = {"xslist": config} if config is not None else {}
    factory = CrawlerFactory(HttpClient(web=web, browser=pool), configs)  # type: ignore[arg-type]
    crawler = await factory.get_actor("xslist")
    assert crawler is not None
    return crawler, web, solver, direct


@pytest.mark.asyncio
async def test_without_solver_url_nothing_is_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    crawler, web, solver, direct = await _pooled_crawler(monkeypatch, solver_url="")

    with pytest.raises(SourceError) as caught:
        await crawler.fetch("今永さな")

    assert caught.value.reason is FailureReason.CRAWLER_UNAVAILABLE
    assert caught.value.detail == "solver not configured (network.browser.solver_url)"
    assert web.calls == []
    assert solver.calls == 0
    direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_imported_clearance_cookie_does_not_open_the_direct_path(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SiteConfig(cookie={"cf_clearance": "x"})
    crawler, web, solver, direct = await _pooled_crawler(monkeypatch, config=config)

    assert await crawler.client.get_html(MODEL_URL) == "<html>ok</html>"

    assert solver.calls == 1
    assert web.calls == []
    direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_paused_source_raises_without_direct_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = RequestFailure(kind=FailureKind.TIMEOUT, message="browser timeout")
    crawler, web, solver, direct = await _pooled_crawler(
        monkeypatch, result=(None, timeout), failure_pause_threshold=1, failure_pause_s=60.0
    )
    with pytest.raises(RequestError):
        await crawler.client.get_html(MODEL_URL)

    with pytest.raises(RequestError) as caught:
        await crawler.client.get_html(MODEL_URL)

    assert caught.value.detail == BROWSER_PAUSED_DETAIL
    assert solver.calls == 1
    assert web.calls == []
    direct.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["check_connectivity", "check"])
async def test_connectivity_check_goes_through_solver(monkeypatch: pytest.MonkeyPatch, via: str) -> None:
    crawler, web, solver, direct = await _pooled_crawler(monkeypatch)

    if via == "check":
        outcome = await crawler.client.check(BASE)
    else:
        outcome = await crawler.check_connectivity()

    assert outcome.status is ConnectivityStatus.OK
    assert solver.calls == 1
    assert web.calls == []
    direct.assert_not_awaited()


# (方法名, 调用, 通道上对应的方法)
_DIRECT_METHODS: list[tuple[str, Callable[[HttpClient, Path], Awaitable[Any]], str]] = [
    ("request", lambda c, _: c.request("GET", MODEL_URL), "request"),
    ("get_text", lambda c, _: c.get_text(MODEL_URL), "get_text"),
    ("get_json", lambda c, _: c.get_json(MODEL_URL), "get_json"),
    ("get_bytes", lambda c, _: c.get_bytes(MODEL_URL), "get_bytes"),
    ("post_json", lambda c, _: c.post_json(MODEL_URL, json={}), "post_json"),
    ("post_html", lambda c, _: c.post_html(MODEL_URL, data={}), "post_text"),
    ("download", lambda c, path: c.download(MODEL_URL, path / "a.jpg"), "download"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "call", "channel"), _DIRECT_METHODS, ids=[m[0] for m in _DIRECT_METHODS])
async def test_direct_request_methods_are_locked_for_solver_only(
    tmp_path: Path, name: str, call: Callable[[HttpClient, Path], Awaitable[Any]], channel: str
) -> None:
    web = _RecordingWeb()
    base = HttpClient(web=web)  # type: ignore[arg-type]

    with pytest.raises(SourceError) as caught:
        await call(base.for_source("xslist", None, solver_only=True), tmp_path)
    assert caught.value.reason is FailureReason.CRAWLER_UNAVAILABLE
    assert caught.value.detail == "solver only"
    assert web.calls == []

    await call(base.for_source("plain", SiteConfig()), tmp_path)
    assert web.calls == [channel]
