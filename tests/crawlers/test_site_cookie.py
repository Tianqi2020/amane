"""站点 cookie 的结构性接通: 配置 ``site_config.<站>.cookie`` 后, 该站发出的每个请求都必须带上它."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest
from curl_cffi.requests import Headers

from amane.config import SiteConfig
from amane.crawlers.actor import actor_registry
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.http import HttpClient, registered_domain
from amane.crawlers.models import SearchQuery
from amane.crawlers.registry import registry
from amane.enums import BrowserBackendName, BrowserMode

_SENTINEL = {"amane_sentinel": "1"}
_HTML = "<html><body><p>x</p></body></html>"


@dataclass
class _Call:
    channel: str
    url: str
    cookies: dict[str, str] | None


@dataclass
class _FakeWeb:
    """记录每次出站请求的 cookie; 应答是空页面 / 空 JSON, 爬虫解析失败不影响记录."""

    calls: list[_Call] = field(default_factory=list)

    def _record(self, channel: str, url: str, cookies: dict[str, str] | None) -> None:
        self.calls.append(_Call(channel, url, dict((cookies() if callable(cookies) else cookies) or {}) or None))

    async def acquire(self, url: str) -> None:
        return None

    async def get_text(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> str:
        self._record("get_text", url, cookies)
        return _HTML

    async def post_text(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> str:
        self._record("post_text", url, cookies)
        return _HTML

    async def get_json(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        self._record("get_json", url, cookies)
        return {}

    async def post_json(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        self._record("post_json", url, cookies)
        return {}

    async def get_bytes(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> bytes:
        self._record("get_bytes", url, cookies)
        return b"{}"

    async def request(self, method: str, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        self._record(f"request:{method}", url, cookies)
        return SimpleNamespace(headers=Headers(), status_code=200, text=_HTML, content=b"{}", url=url, json=dict)

    async def download(self, url: str, dest: Path, **_: Any) -> bool:
        return False


class _FakeBrowser:
    """(fork) 只走过盾服务的来源 (``solver_only``, 如 xslist) 经浏览器通道发请求: 一并记进 ``web.calls``. 不报可用后端, 其余来源照旧直连."""

    def __init__(self, web: _FakeWeb) -> None:
        self._web = web

    solver_configured = True

    def has_usable_backend(self, site_backends: Any = None) -> bool:
        return False

    async def get_page(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> tuple[str, None]:
        self._web._record("get_page", url, cookies)
        return _HTML, None


def _factory(web: _FakeWeb, names: list[str], tmp_path: Path, **overrides: Any) -> CrawlerFactory:
    configs = {
        # (fork) stash-box 来源缺用户名、tmdb 令牌不是三段式时不发请求.
        name: SiteConfig(cookie=dict(_SENTINEL), api_token="test.api.token", api_user="test-user", **overrides)
        for name in names
    }
    http = HttpClient(web=web, browser=_FakeBrowser(web))  # type: ignore[arg-type]
    return CrawlerFactory(http, configs, data_dir=tmp_path)


# 不发出任何出站请求的来源 (本地读取 / 本地数据库): 没有 cookie 可带.
_NO_REQUEST_SITES = frozenset({"local_nfo", "r18dev", "gfriends"})


def _in_site(url: str, domains: set[str]) -> bool:
    host = urlparse(url).hostname or ""
    return any(host == d or host.endswith("." + d) for d in domains)


def _assert_cookie_scoped(name: str, web: _FakeWeb, urls: list[str]) -> None:
    """站点域名 (入口地址的注册域) 及子域的请求带哨兵 cookie, 其它主机的请求不带."""
    if name not in _NO_REQUEST_SITES:
        assert web.calls, f"{name} 没有发出任何请求, 测试没有覆盖到它"
    domains = {registered_domain(urlparse(u).hostname or "") for u in urls}
    wrong = [
        c
        for c in web.calls
        # 无入口地址的来源 (official) 用相对地址探测, 没有主机可判定.
        if urlparse(c.url).hostname
        and _in_site(c.url, domains) != bool(c.cookies and _SENTINEL.items() <= c.cookies.items())
    ]
    assert not wrong, f"{name} 的 cookie 附加范围不对 (站点域名 {sorted(domains)}): {wrong}"


def _profile_urls(crawler: Any) -> list[str]:
    profile = crawler.profile()
    return [crawler.base_url, profile.base_url, *profile.urls]


async def _swallow(coro: Any) -> None:
    # 假应答不是真实页面, 解析失败是预期的; 本测试只关心已发出请求的 cookie.
    with contextlib.suppress(Exception):
        await coro


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(registry.sites()))
async def test_film_site_requests_carry_configured_cookie(name: str, tmp_path: Path) -> None:
    web = _FakeWeb()
    crawler = await _factory(web, [name], tmp_path).get(name)
    assert crawler is not None
    await _swallow(crawler.fetch(SearchQuery(number="ABC-123")))
    await _swallow(crawler.check_connectivity())
    if hasattr(crawler, "_scrape"):
        await _swallow(crawler._scrape(f"{crawler.base_url}/detail/1"))
    _assert_cookie_scoped(name, web, _profile_urls(crawler))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", actor_registry.sites())
async def test_actor_site_requests_carry_configured_cookie(name: str, tmp_path: Path) -> None:
    web = _FakeWeb()
    crawler = await _factory(web, [name], tmp_path).get_actor(name)
    assert crawler is not None
    await _swallow(crawler.fetch("河北彩花"))
    await _swallow(crawler.check_connectivity())
    await _swallow(crawler._scrape(f"{crawler.base_url}/detail/1"))
    _assert_cookie_scoped(name, web, _profile_urls(crawler))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("default", "given", "expected"),
    [
        ({"a": "1"}, None, {"a": "1"}),
        ({"a": "1"}, {"b": "2"}, {"a": "1", "b": "2"}),
        ({"a": "1", "b": "x"}, {"b": "2"}, {"a": "1", "b": "2"}),
        ({}, {"b": "2"}, {"b": "2"}),
        ({}, None, None),
    ],
    ids=["default_only", "merged", "caller_wins", "no_default", "none"],
)
async def test_view_merges_default_cookie_with_caller(
    default: dict[str, str], given: dict[str, str] | None, expected: dict[str, str] | None
) -> None:
    web = _FakeWeb()
    view = HttpClient(web=web).for_source("x", SiteConfig(cookie=default))  # type: ignore[arg-type]
    await view.get_text("https://x.test/a", cookies=given)
    await view.get_json("https://x.test/b", cookies=given)
    await view.post_json("https://x.test/c", json={}, cookies=given)
    await view.get_bytes("https://x.test/d", cookies=given)
    await view.post_html("https://x.test/e", data={}, cookies=given)
    await view.get_html("https://x.test/f", cookies=given)
    outcome = await view.check("https://x.test/g", cookies=given)
    assert outcome is not None
    assert [c.cookies for c in web.calls] == [expected] * len(web.calls)
    assert len(web.calls) == 7


@pytest.mark.asyncio
async def test_rendered_path_carries_default_cookie() -> None:
    browser = MagicMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.CAMOUFOX,))
    seen: list[Any] = []

    async def get_page(url: str, **kwargs: Any) -> tuple[str, None]:
        seen.append(kwargs["cookies"])
        return _HTML, None

    browser.get_page = get_page
    web = _FakeWeb()
    view = HttpClient(web=web, browser=browser).for_source(  # type: ignore[arg-type]
        "x", SiteConfig(cookie={"a": "1", "b": "x"}, use_browser=BrowserMode.ALWAYS)
    )
    await view.get_html("https://x.test/a", cookies={"b": "2"})
    outcome = await view.check("https://x.test/b")
    assert outcome is not None
    assert seen == [{"a": "1", "b": "2"}, {"a": "1", "b": "x"}]
    assert web.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["film", "actor"])
async def test_javdb_requests_carry_configured_cookie(scope: str, tmp_path: Path) -> None:
    """javdb 的刮削与演员两条路径的每个请求都带用户配置的 cookie (会话 cookie 通常由用户登录后填写)."""
    cookie = {"_jdb_session": "abc", "over18": "1"}
    web = _FakeWeb()
    factory = CrawlerFactory(HttpClient(web=web), {"javdb": SiteConfig(cookie=cookie)}, data_dir=tmp_path)  # type: ignore[arg-type]
    if scope == "film":
        crawler = await factory.get("javdb")
        assert crawler is not None
        await _swallow(crawler.fetch(SearchQuery(number="ABC-123")))
        await _swallow(crawler._scrape("https://javdb.com/v/abc"))  # type: ignore[attr-defined]
    else:
        actor = await factory.get_actor("javdb")
        assert actor is not None
        await _swallow(actor.fetch("河北彩花"))
        await _swallow(actor._scrape("https://javdb.com/actors/abc"))
    assert web.calls
    for call in web.calls:
        assert call.cookies is not None
        assert cookie.items() <= call.cookies.items(), call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "attached"),
    [
        ("https://www.dmm.co.jp/a", True),
        ("https://dmm.co.jp/a", True),
        ("https://api.video.dmm.co.jp/graphql", True),
        ("https://pics.dmm.co.jp/x.jpg", True),
        ("https://evil-dmm.co.jp/a", False),
        ("https://dmm.co.jp.evil.example/a", False),
        ("https://cdn.third-party.example/a", False),
    ],
)
async def test_default_cookie_is_limited_to_site_domain(url: str, attached: bool) -> None:
    web = _FakeWeb()
    view = HttpClient(web=web).for_source(  # type: ignore[arg-type]
        "dmm", SiteConfig(cookie={"k": "v"}), ["https://www.dmm.co.jp"]
    )
    await view.get_text(url)
    await view.get_text(url, cookies={"own": "1"})
    expected = [{"k": "v"}, {"k": "v", "own": "1"}] if attached else [None, {"own": "1"}]
    assert [c.cookies for c in web.calls] == expected


@pytest.mark.parametrize(
    ("host", "domain"),
    [
        ("www.dmm.co.jp", "dmm.co.jp"),
        ("javdb.com", "javdb.com"),
        ("a.b.example.com", "example.com"),
        ("127.0.0.1", "127.0.0.1"),
    ],
)
def test_registered_domain(host: str, domain: str) -> None:
    assert registered_domain(host) == domain


@pytest.mark.asyncio
async def test_configured_base_url_extends_site_domains() -> None:
    web = _FakeWeb()
    view = HttpClient(web=web).for_source(  # type: ignore[arg-type]
        "dmm", SiteConfig(cookie={"k": "v"}, base_url="https://mirror.example/x"), ["https://www.dmm.co.jp"]
    )
    await view.get_text("https://m.mirror.example/a")
    assert web.calls[0].cookies == {"k": "v"}


@pytest.mark.asyncio
async def test_configured_cookie_never_leaves_site_domains_even_when_caller_passes_it(tmp_path: Path) -> None:
    """爬虫普遍传 ``cookies=self.cookies`` (已含配置的 cookie): 站外 URL 上这些值也不能发出, 调用方自己的 cookie 照发."""
    web = _FakeWeb()
    base = HttpClient(web=web)  # type: ignore[arg-type]
    client = base.for_source(
        "javlibrary", SiteConfig(cookie={"sid": "SECRET", "same": "x"}), ["https://www.javlibrary.com"]
    )
    configured = {"sid": "SECRET", "same": "x"}

    await client.get_text("https://cdn.example.net/a.js", cookies=configured)
    await client.get_text("https://cdn.example.net/a.js", cookies={**configured, "mine": "1", "same": "other"})
    await client.get_text("https://cdn.example.net/a.js", cookies={"mine": "1"})
    await client.get_text("https://www.javlibrary.com/x", cookies=configured)  # 站内不受影响

    assert [c.cookies for c in web.calls] == [None, {"mine": "1", "same": "other"}, {"mine": "1"}, configured]


def test_javdb_login_probe_declares_only_remember_me_token() -> None:
    """只为过 over18 导入了 ``_jdb_session`` 的匿名用户不纳入熔断."""
    from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE

    assert JAVDB_LOGIN_PROBE.login_cookie_names == ("remember_me_token",)
