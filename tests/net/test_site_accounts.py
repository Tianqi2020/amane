"""(fork) javdb 多账号: 一次刮削绑定一个账号, cookie、出口、限速、请求预算都跟着它走. 见 ``net/site_accounts.py``.

cookie 值与代理地址全是假的.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from amane.config import HotSettings
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FetchOptions, SearchQuery
from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE, JavDBCrawler
from amane.enums import BrowserMode
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.net.exit_errors import ExitsUnavailable
from amane.net.http import RateLimiters, WebClient
from amane.net.proxy_pool import BLOCK_LADDER, ExitHealth, ExitRouter
from amane.net.site_accounts import AccountPicker
from amane.net.site_session import SessionStore, account_bound, bound_session
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

HOST = "javdb.test"
MAIN_EXIT, B_EXIT = "http://main.exit.test:1", "http://b.exit.test:2"
LOGIN = "remember_me_token"
OK_PAGE = b"<html><body><a href='/logout'>x</a></body></html>"
CHALLENGE = {"cf-mitigated": "challenge"}


class _Site:
    """按请求给应答的假站点, 记下每次请求走的代理与带的 cookie."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, dict[str, str]]] = []
        self.reply: Callable[[str | None], _StubResponse] = lambda _proxy: _StubResponse(content=OK_PAGE)

    async def request(self, _method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls.append((url, kwargs.get("proxy"), dict(kwargs.get("cookies") or {})))
        response = self.reply(kwargs.get("proxy"))
        response.url = url
        response.text = response.content.decode()  # type: ignore[attr-defined]
        return response

    def proxies(self) -> list[str | None]:
        return [proxy for _, proxy, _ in self.calls]


class _Crawler(JavDBCrawler):
    """每次刮削取两页 (搜索 + 详情)."""

    async def _fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> None:
        for page in ("search", "v/abc"):
            await self.client.get_html(f"https://{HOST}/{page}", cookies=self.cookies)


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, accounts: dict[str, Any], **site: Any) -> None:
        self.site = _Site()
        self.now = [1000.0]
        self.health = ExitHealth(lambda: self.now[0])
        self.wall = [1_800_000_000.0]
        self.writes: list[tuple[str, dict[str, str]]] = []
        self.store = SessionStore(
            persist=lambda key, cookie, _expires, _known: self.writes.append((key, dict(cookie))),
            min_interval=0,
            wall_clock=lambda: self.wall[0],
        )
        self.monkeypatch = monkeypatch
        self.site_config = {"proxy_exits": ["main"], "rate_limit": 100.0, "jitter_seconds": 0, **site}
        self.site_config.setdefault("cookie", {LOGIN: "MAIN-FAKE", "_jdb_session": "MAIN-SESSION", "theme": "auto"})
        self.build(accounts)

    def build(self, accounts: dict[str, Any], **network: Any) -> None:
        self.hot = HotSettings.model_validate(
            {
                "network": {
                    "proxy_exits": {"main": {"url": MAIN_EXIT}, "b": {"url": B_EXIT}},
                    **network,
                },
                "scraping": {"site_config": {"javdb": {**self.site_config, "accounts": accounts}}},
            }
        )
        cfg = self.hot.scraping.site_config["javdb"]
        self.store.sync({"javdb": cfg}, {"javdb": frozenset({HOST})}, {"javdb": frozenset({LOGIN})})
        limiters = RateLimiters.from_config({}, {"javdb": cfg}, {"javdb": [f"https://{HOST}/"]}, default_rate=1000)
        router = ExitRouter.from_config(
            self.hot, {"javdb": [f"https://{HOST}/"]}, {"javdb": ["javdbimg.test"]}, self.health, limiters
        )
        assert router is not None
        self.router = router
        self.web = WebClient(limiters=limiters, exit_router=router, sessions=self.store, max_retries=0)
        stub_web_session(self.monkeypatch, self.web, self.site)
        self.client = HttpClient(self.web, sessions=self.store).for_source(
            "javdb", cfg, [f"https://{HOST}/"], JAVDB_LOGIN_PROBE
        )
        self.crawler = _Crawler(self.client, cfg)

    async def fetch(self) -> None:
        await self.crawler.fetch(SearchQuery(number="ABC-001"))

    def picker(self) -> AccountPicker:
        picker = self.client.account_picker()
        assert picker is not None
        return picker


def _account(name: str = "B", **extra: Any) -> dict[str, Any]:
    return {"exits": ["b"], "cookie": {LOGIN: f"{name}-FAKE", "_jdb_session": f"{name}-SESSION"}, **extra}


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(monkeypatch, {"b": _account()})


@pytest.mark.asyncio
async def test_without_other_accounts_nothing_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch, {"off": _account(enabled=False)})
    assert rig.client.account_picker() is None
    await rig.fetch()
    assert rig.site.proxies() == [MAIN_EXIT, MAIN_EXIT]
    plan = rig.router.plan_for(HOST)
    assert plan is not None and not plan.accounts and plan.scope == "site" and plan.sticky


@pytest.mark.asyncio
async def test_scrapes_alternate_and_never_mix_accounts(rig: Rig) -> None:
    """一次刮削的两页同一个账号、同一个出口; 下一次换另一个. 主账号的 cookie 值不会出现在另一个账号的请求里."""
    for _ in range(4):
        await rig.fetch()
    assert rig.site.proxies() == [MAIN_EXIT, MAIN_EXIT, B_EXIT, B_EXIT] * 2
    for _url, proxy, cookies in rig.site.calls:
        mine = "MAIN" if proxy == MAIN_EXIT else "B"
        assert (cookies[LOGIN], cookies["_jdb_session"]) == (f"{mine}-FAKE", f"{mine}-SESSION")
        assert not any(value.startswith("MAIN") for value in cookies.values()) or mine == "MAIN"


@pytest.mark.asyncio
async def test_concurrent_scrapes_use_different_accounts(rig: Rig) -> None:
    await asyncio.gather(rig.fetch(), rig.fetch())
    assert sorted(p or "" for p in rig.site.proxies()) == sorted([MAIN_EXIT] * 2 + [B_EXIT] * 2)
    assert set(rig.store.account_use.active.values()) == {0}


@pytest.mark.asyncio
async def test_each_account_has_its_own_pace_and_the_primary_keeps_the_site_one(rig: Rig) -> None:
    plan = rig.router.plan_for(HOST)
    assert plan is not None
    main = await rig.router.begin(HOST)
    token = bound_session.set("javdb@b")
    other = await rig.router.begin(HOST)
    bound_session.reset(token)
    assert main is not None and other is not None and (main.name, other.name) == ("main", "b")
    assert rig.router.limiter(main) is rig.router.limiters.get(HOST)  # 与浏览器渲染共用一份
    assert rig.router.limiter(other) is not rig.router.limiter(main)
    assert rig.router.limiter(other).time_period == pytest.approx(1 / 100)


def test_images_keep_the_route_and_pace_they_had(rig: Rig) -> None:
    """图床不分账号: 不能跟着账号的页面间隔 (10 秒一次) 走."""
    plan = rig.router.plan_for("c0.javdbimg.test")
    assert plan is not None and not plan.accounts and plan.scope == "site"
    assert [spec.name for spec in plan.exits] == ["main"]


@pytest.mark.asyncio
async def test_new_cookies_are_saved_to_the_account_that_got_them(rig: Rig) -> None:
    def reply(proxy: str | None) -> _StubResponse:
        name = "MAIN" if proxy == MAIN_EXIT else "B"
        return _StubResponse(content=OK_PAGE, headers={"set-cookie": f"_jdb_session={name}-NEW; Path=/"})

    rig.site.reply = reply
    await rig.fetch()
    await rig.fetch()
    rig.store.flush()
    saved = dict(rig.writes)
    assert saved["javdb"]["_jdb_session"] == "MAIN-NEW" and saved["javdb@b"]["_jdb_session"] == "B-NEW"
    assert saved["javdb@b"][LOGIN] == "B-FAKE"


@pytest.mark.parametrize("limit", ["hourly_limit", "daily_limit"])
@pytest.mark.asyncio
async def test_budgets_are_counted_per_account(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    rig = Rig(monkeypatch, {"b": {**_account(), limit: 2}}, hourly_limit=100)
    for _ in range(4):
        await rig.fetch()
    assert rig.site.proxies().count(B_EXIT) == 2  # 用完之后都给主账号
    assert rig.store.budget_status("javdb@b") == (2, 2) and rig.store.budget_status("javdb") == (6, 6)


@pytest.mark.asyncio
async def test_rate_limited_account_hands_the_scrape_over(rig: Rig) -> None:
    def reply(proxy: str | None) -> _StubResponse:
        if proxy == MAIN_EXIT:
            return _StubResponse(status=429, headers={"Retry-After": "600"})
        return _StubResponse(content=OK_PAGE)

    rig.site.reply = reply
    await rig.fetch()
    assert rig.site.proxies() == [MAIN_EXIT, B_EXIT, B_EXIT]
    await rig.fetch()
    assert rig.site.proxies()[3:] == [B_EXIT, B_EXIT]  # 冷却期间不再分给主账号


@pytest.mark.asyncio
async def test_lost_login_does_not_spread_to_the_other_account(rig: Rig) -> None:
    async def wall(_query: SearchQuery, _options: FetchOptions | None = None) -> None:
        await rig.client.get_html(f"https://{HOST}/search")
        raise SourceError(FailureReason.LOGIN_REQUIRED, url=f"https://{HOST}/login", detail="login_page")

    rig.monkeypatch.setattr(rig.crawler, "_fetch", wall)
    with pytest.raises(SourceError):
        await rig.fetch()
    assert rig.site.proxies() == [MAIN_EXIT]  # 没有拿另一个账号去试
    main, other = rig.store.get("javdb"), rig.store.get("javdb@b")
    assert main is not None and other is not None and main.circuit_open() and not other.circuit_open()
    assert rig.store.open_account("javdb") is other


@pytest.mark.asyncio
async def test_challenge_never_sends_another_account_through_the_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """浏览器走主账号的代理: 另一个账号遇到质询时停用它的出口, 不把它的登录态交给浏览器."""
    rig = Rig(monkeypatch, {"b": _account()}, cookie={}, use_browser=BrowserMode.ALWAYS)
    rig.site.reply = lambda _proxy: _StubResponse(status=403, headers=CHALLENGE)
    with pytest.raises((RequestError, SourceError)):
        await rig.fetch()  # 主账号没有登录 cookie: 只分给 b
    assert set(rig.site.proxies()) == {B_EXIT}
    assert rig.router.account_wait("javdb@b") == pytest.approx(BLOCK_LADDER[0])


@pytest.mark.asyncio
async def test_account_removed_midway_finishes_with_its_own_login(rig: Rig) -> None:
    """刮削做到一半时设置里删掉了它绑定的账号: 剩下的请求仍用它自己的 cookie 与出口, 不能换成主账号的 cookie."""
    await rig.fetch()  # 主账号
    old_crawler, old_client = rig.crawler, rig.client

    async def two_pages(_query: SearchQuery, _options: FetchOptions | None = None) -> None:
        await old_client.get_html(f"https://{HOST}/search", cookies=old_crawler.cookies)
        rig.build({})
        await old_client.get_html(f"https://{HOST}/v/abc", cookies=old_crawler.cookies)

    rig.monkeypatch.setattr(old_crawler, "_fetch", two_pages)
    await old_crawler.fetch(SearchQuery(number="ABC-002"))
    assert [(proxy, cookies[LOGIN]) for _, proxy, cookies in rig.site.calls[2:]] == [(B_EXIT, "B-FAKE")] * 2
    assert rig.store.accounts("javdb") == [rig.store.get("javdb")]


@pytest.mark.asyncio
async def test_unbound_requests_use_the_primary_account(rig: Rig) -> None:
    await rig.client.get_html(f"https://{HOST}/anything")
    _, proxy, cookies = rig.site.calls[0]
    assert proxy == MAIN_EXIT and cookies[LOGIN] == "MAIN-FAKE"


@pytest.mark.asyncio
async def test_account_with_an_unknown_exit_gets_no_scrapes(rig: Rig) -> None:
    rig.build({"b": _account(exits=["gone"]), "c": _account("C")})
    assert [s.site for s in rig.picker().candidates()] == ["javdb", "javdb@c"]
    with account_bound("javdb@b"), pytest.raises(ExitsUnavailable):  # 不能带着它的 cookie 从主账号的 IP 发出
        await rig.client.get_html(f"https://{HOST}/v/abc")
    assert rig.site.calls == []


def test_accounts_survive_surfshark_nodes(rig: Rig) -> None:
    """启用 Surfshark 节点时路由另建一份, 账号的出口也要带过去."""
    from amane.net.surfshark_exits import NodeExitRouter

    nodes = NodeExitRouter(
        rig.router.plans,
        rig.health,
        rig.router.limiters,
        network_rates={},
        node_hosts={},
        line=None,  # type: ignore[arg-type]
        account_exits=rig.router.account_exits,
        account_hosts=rig.router.account_hosts,
    )
    assert dict(nodes.account_exits) == dict(rig.router.account_exits) and set(nodes.account_exits) == {
        "javdb",
        "javdb@b",
    }
