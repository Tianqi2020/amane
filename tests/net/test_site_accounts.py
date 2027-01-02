"""(fork) javdb 多账号: 一次刮削绑定一个账号, cookie、出口、限速、请求预算都跟着它走. 见 ``net/site_accounts.py``.

cookie 值与代理地址全是假的.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.app.runtime import site_proxy_overrides, unavailable_sites_of
from amane.config import HotSettings, SiteConfig
from amane.crawlers.http import HttpClient, capture_detail, collect_details
from amane.crawlers.models import FetchOptions, SearchQuery
from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE, JavDBCrawler
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.net.exit_errors import ExitsUnavailable
from amane.net.http import RateLimiters, WebClient
from amane.net.proxy_pool import BLOCK_LADDER, ExitHealth, ExitLease, ExitRouter
from amane.net.site_accounts import CHALLENGE_REST_S, AccountPicker
from amane.net.site_session import SessionStore, account_bound, bound_session
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

HOST = "javdb.test"
MAIN_EXIT, B_EXIT, C_EXIT = "http://main.exit.test:1", "http://b.exit.test:2", "http://c.exit.test:3"
EXITS = {"main": {"url": MAIN_EXIT}, "b": {"url": B_EXIT}, "c": {"url": C_EXIT}}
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

    scheme = "https"

    async def _fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> None:
        for page in ("search", "v/abc"):
            with capture_detail():
                await self.client.get_html(f"{self.scheme}://{HOST}/{page}", cookies=self.cookies)


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, accounts: dict[str, Any], **site: Any) -> None:
        self.site = _Site()
        self.now = [1000.0]
        self.health = ExitHealth(lambda: self.now[0])
        self.wall = [1_800_000_000.0]
        self.writes: list[tuple[str, dict[str, str]]] = []
        self.lost: list[tuple[str, bool]] = []
        self.suspended: list[tuple[str, float | None]] = []
        self.exits: dict[str, Any] = EXITS
        self.stubbed = True
        self.store = SessionStore(
            persist=lambda key, cookie, _expires, _known: self.writes.append((key, dict(cookie))),
            min_interval=0,
            wall_clock=lambda: self.wall[0],
            clock=lambda: self.now[0],
            on_login_state=lambda key, lost: self.lost.append((key, lost)),
            on_suspension=lambda key, until: self.suspended.append((key, until)),
        )
        self.monkeypatch = monkeypatch
        self.site_config = {"proxy_exits": ["main"], "rate_limit": 100.0, "jitter_seconds": 0, **site}
        self.site_config.setdefault("cookie", {LOGIN: "MAIN-FAKE", "_jdb_session": "MAIN-SESSION", "theme": "auto"})
        self.build(accounts)

    def build(self, accounts: dict[str, Any], **network: Any) -> None:
        self.hot = HotSettings.model_validate(
            {
                "network": {"proxy_exits": self.exits, **network},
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
        self.store.exit_wait = router.account_wait
        self.web = WebClient(limiters=limiters, exit_router=router, sessions=self.store, max_retries=0)
        if self.stubbed:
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
    assert rig.store.open_accounts("javdb") == [other]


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


# ---- 账号之间不串登录信息 ----


@pytest.mark.asyncio
async def test_cookies_set_by_the_site_never_ride_along_with_another_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """真的 curl 会话: 站点下发的 cookie 会进连接共用的 cookie 罐, 不能随下一个账号的请求发出."""
    seen: dict[str, list[str]] = {"MAIN": [], "B": []}

    def proxy(name: str) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Any]:
        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            lines = [line for line in head.split("\r\n") if line.lower().startswith("cookie:")]
            seen[name].append(lines[0] if lines else "")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
                + f"Set-Cookie: _jdb_session={name}-ROTATED; domain={HOST}; path=/\r\n".encode()
                + f"Set-Cookie: only_{name.lower()}={name}-EXTRA; path=/\r\n".encode()
                + f"Content-Length: {len(OK_PAGE)}\r\n\r\n".encode()
                + OK_PAGE
            )
            await writer.drain()
            writer.close()

        return handle

    servers = {name: await asyncio.start_server(proxy(name), "127.0.0.1", 0) for name in seen}
    ports = {name: server.sockets[0].getsockname()[1] for name, server in servers.items()}
    rig = Rig(monkeypatch, {})
    rig.stubbed = False
    rig.exits = {"main": {"url": f"http://127.0.0.1:{ports['MAIN']}"}, "b": {"url": f"http://127.0.0.1:{ports['B']}"}}
    rig.build({"b": {"exits": ["b"], "cookie": {LOGIN: "B-FAKE"}}})
    rig.crawler.scheme = "http"
    try:
        for _ in range(4):
            await rig.fetch()
    finally:
        await rig.web.close()
        for server in servers.values():
            server.close()
    assert [len(v) for v in seen.values()] == [4, 4]
    assert not any("B-" in line for line in seen["MAIN"]) and not any("MAIN" in line for line in seen["B"])
    assert "_jdb_session" not in seen["B"][0]
    for name, lines in seen.items():
        assert all(line.count("_jdb_session=") == 1 and f"{name}-ROTATED" in line for line in lines[1:]), name


@pytest.mark.asyncio
async def test_old_network_stack_stops_using_an_exit_the_account_has_left(rig: Rig) -> None:
    """刮削做到一半时 b 换了出口并重新登录: 旧网络栈不能把新 cookie 从旧出口发出, 这次刮削改由别的账号重来."""
    await rig.fetch()  # 主账号
    old, old_client = rig.crawler, rig.client
    pages = iter(range(10))

    async def two_pages(_query: SearchQuery, _options: FetchOptions | None = None) -> None:
        await old_client.get_html(f"https://{HOST}/search", cookies=old.cookies)
        if next(pages) == 0:
            rig.build({"b": {"exits": ["c"], "cookie": {LOGIN: "B-NEW"}}})
        await old_client.get_html(f"https://{HOST}/v/abc", cookies=old.cookies)

    rig.monkeypatch.setattr(old, "_fetch", two_pages)
    await old.fetch(SearchQuery(number="ABC-002"))
    assert rig.site.proxies()[2:] == [B_EXIT, MAIN_EXIT, MAIN_EXIT]
    await rig.fetch()  # 新网络栈: b 走新出口
    assert [(p, c[LOGIN]) for _, p, c in rig.site.calls[5:]] == [(C_EXIT, "B-NEW")] * 2


@pytest.mark.asyncio
async def test_swapped_exits_are_refused_by_the_old_stack_for_both_accounts(rig: Rig) -> None:
    old_client, old_router = rig.client, rig.router
    rig.site_config["proxy_exits"] = ["b"]
    rig.build({"b": _account(exits=["main"])})
    for key in ("javdb", "javdb@b"):
        with account_bound(key), pytest.raises(ExitsUnavailable):
            await old_client.get_html(f"https://{HOST}/search")
        assert old_router.account_wait(key) == math.inf
    with pytest.raises(ExitsUnavailable):  # 没绑定的请求用主账号, 同样不能从旧出口发
        await old_client.get_html(f"https://{HOST}/search")
    assert rig.site.calls == []


@pytest.mark.asyncio
async def test_request_queued_before_the_exit_changed_is_not_sent(rig: Rig) -> None:
    """两个账号互换出口时, 已经选好出口、在限速桶前排队的请求: 轮到时 cookie 是新的, 不能还从旧出口发出."""
    permit = ExitLease.permit

    async def swapped_while_waiting(lease: ExitLease) -> None:
        rig.monkeypatch.setattr(ExitLease, "permit", permit)
        rig.site_config.update(proxy_exits=["b"], cookie={LOGIN: "MAIN-NEW"})
        rig.build({"b": {"exits": ["main"], "cookie": {LOGIN: "B-NEW"}}})
        await permit(lease)

    for key in ("javdb", "javdb@b"):
        rig.site_config["proxy_exits"] = ["main"]
        rig.build({"b": _account()})
        old = rig.client
        rig.monkeypatch.setattr(ExitLease, "permit", swapped_while_waiting)
        with account_bound(key), pytest.raises(ExitsUnavailable):
            await old.get_html(f"https://{HOST}/search")
    assert rig.site.calls == []


class _Browser:
    def __init__(self, default_proxy: str | None = None, chain: tuple[BrowserBackendName, ...] = ()) -> None:
        self.proxies: list[str | None] = []
        self.skipped: list[set[Any]] = []
        self.has_default_proxy = default_proxy is not None
        self.chain = chain or (BrowserBackendName.BSK, BrowserBackendName.SOLVER)

    def resolve(self, _backend: Any) -> tuple[BrowserBackendName, ...]:
        return self.chain

    async def get_page(self, _url: str, *, proxy: str | None, skip: Any = (), **_kwargs: Any) -> tuple[str, None]:
        self.proxies.append(proxy)
        self.skipped.append(set(skip))
        return OK_PAGE.decode(), None


@pytest.mark.parametrize(
    ("site", "network", "exits", "expected"),
    [
        pytest.param({"proxy": B_EXIT}, {}, ["b"], MAIN_EXIT, id="站点代理是另一个账号的出口"),
        pytest.param({}, {"proxy": B_EXIT}, ["global"], MAIN_EXIT, id="另一个账号走全局代理"),
        pytest.param({"proxy_exits": [], "use_proxy": False}, {}, ["b"], None, id="主账号直连"),
        pytest.param(
            {"proxy_exits": [], "use_proxy": False},
            {"proxy": B_EXIT},
            ["b"],
            "refused",
            id="直连但浏览器只能走全局代理",
        ),
    ],
)
@pytest.mark.asyncio
async def test_browser_uses_the_exit_of_the_primary_account(
    monkeypatch: pytest.MonkeyPatch,
    site: dict[str, Any],
    network: dict[str, Any],
    exits: list[str],
    expected: str | None,
) -> None:
    rig = Rig(monkeypatch, {"b": _account(exits=exits)}, use_browser=BrowserMode.ALWAYS, **site)
    rig.build({"b": _account(exits=exits)}, **network)
    browser = _Browser(rig.hot.network.proxy)
    monkeypatch.setattr(rig.client, "_browser", browser)
    with account_bound("javdb"):
        if expected == "refused":
            with pytest.raises(SourceError, match="browser unavailable"):
                await rig.client.get_html(f"https://{HOST}/search")
        else:
            await rig.client.get_html(f"https://{HOST}/search")
    assert browser.proxies == ([] if expected == "refused" else [expected])
    assert rig.site.calls == []

    assert browser.skipped == ([] if expected == "refused" else [{BrowserBackendName.BSK}])

    old = rig.client  # 主账号换了出口: 旧网络栈的渲染也不发
    rig.site_config.update(proxy_exits=["c"], use_proxy=True)
    rig.build({"b": _account(exits=exits)}, **network)
    with account_bound("javdb"), pytest.raises(ExitsUnavailable):
        await old.get_html(f"https://{HOST}/search")
    assert len(browser.proxies) == (0 if expected == "refused" else 1)


@pytest.mark.parametrize(
    ("chain", "solver_only", "refused"),
    [
        pytest.param((BrowserBackendName.PATCHRIGHT,), False, False, id="只用本机浏览器"),
        pytest.param((BrowserBackendName.CAMOUFOX, BrowserBackendName.PATCHRIGHT), False, False, id="两个本机浏览器"),
        pytest.param((BrowserBackendName.PATCHRIGHT, BrowserBackendName.SOLVER), False, True, id="可能落到过盾服务"),
        pytest.param((BrowserBackendName.PATCHRIGHT,), True, True, id="只走过盾服务"),
    ],
)
@pytest.mark.asyncio
async def test_direct_primary_is_refused_only_when_the_solver_may_render(
    monkeypatch: pytest.MonkeyPatch, chain: tuple[BrowserBackendName, ...], solver_only: bool, refused: bool
) -> None:
    """(fork) 过盾复用代理只管过盾服务: 主账号直连时, 只用本机浏览器 (没给代理就直连, Q588 ①) 照样渲染,
    可能交给过盾服务 (没给代理就走复用代理) 的才不发."""
    rig = Rig(
        monkeypatch, {"b": _account(exits=["b"])}, use_browser=BrowserMode.ALWAYS, proxy_exits=[], use_proxy=False
    )
    rig.build({"b": _account(exits=["b"])}, proxy=B_EXIT)
    browser = _Browser(B_EXIT, chain=chain)
    monkeypatch.setattr(rig.client, "_browser", browser)
    monkeypatch.setattr(rig.client, "_solver_only", solver_only)
    with account_bound("javdb"):
        if refused:
            with pytest.raises(SourceError, match="browser unavailable"):
                rig.client.render_proxy(f"https://{HOST}/search")
        else:
            assert rig.client.render_proxy(f"https://{HOST}/search") is None


@pytest.mark.asyncio
async def test_primary_is_not_rendered_in_the_users_own_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """bsk 不听代理设置, 从本机直连发出, 那可能正是另一个账号的出口; 只配了它时换别的账号."""
    rig = Rig(monkeypatch, {"b": _account()}, use_browser=BrowserMode.ALWAYS)
    browser = _Browser(chain=(BrowserBackendName.BSK,))
    monkeypatch.setattr(rig.client, "_browser", browser)
    with account_bound("javdb"), pytest.raises(SourceError, match="browser unavailable"):
        await rig.client.get_html(f"https://{HOST}/search")
    assert browser.proxies == [] and rig.site.calls == []


# ---- 主账号的出口与没有其他账号时一致 ----


@pytest.mark.parametrize(
    ("exits", "site"),
    [
        pytest.param(EXITS, {}, id="没选出口"),
        pytest.param(EXITS, {"proxy": "http://site.exit.test:9"}, id="站点代理"),
        pytest.param(EXITS, {"proxy": B_EXIT}, id="站点代理就是池里的出口"),
        pytest.param(EXITS, {"use_proxy": False}, id="直连"),
        pytest.param(EXITS, {"proxy_exits": ["c"]}, id="选了出口"),
        pytest.param(
            {**EXITS, "off": {"url": "http://off.test:4", "enabled": False}},
            {"proxy_exits": ["off", "main"]},
            id="第一个已停用",
        ),
        pytest.param(EXITS, {"proxy_exits": ["main"], "exit_region": "jp"}, id="地区不符"),
        pytest.param({}, {"proxy_exits": ["direct"]}, id="池为空"),
        pytest.param({}, {"proxy_exits": ["direct"], "proxy": "http://site.exit.test:9"}, id="池为空且有站点代理"),
    ],
)
def test_primary_exit_is_the_same_with_and_without_other_accounts(exits: dict[str, Any], site: dict[str, Any]) -> None:
    def route(accounts: dict[str, Any]) -> str | None:
        hot = HotSettings.model_validate(
            {
                "network": {"proxy": "http://global.test:8", "proxy_exits": exits},
                "scraping": {"site_config": {"javdb": {**site, "accounts": accounts}}},
            }
        )
        urls = {"javdb": [f"https://{HOST}/"]}
        router = ExitRouter.from_config(hot, urls, {}, ExitHealth(), RateLimiters(100))
        plan = router.plan_for(HOST) if router is not None else None
        if plan is not None:
            return plan.exits[0].proxy
        return site_proxy_overrides(hot.scraping.site_config, urls, {}).get(HOST, hot.network.proxy)

    assert route({"x": {"exits": ["direct"]}}) == route({})


def test_cooling_is_looked_up_on_the_mirror_the_requests_go_to(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch, {"b": _account()}, base_url="https://mirror.test")
    spec = rig.router.account_exits["javdb@b"]
    rig.health.cool(spec, "mirror.test", 600)
    assert rig.router.account_wait("javdb@b") == pytest.approx(600)


# ---- 什么时候停用出口、换账号 ----


@pytest.mark.asyncio
async def test_one_refused_page_does_not_stop_the_accounts(rig: Rig) -> None:
    rig.site.reply = lambda _proxy: _StubResponse(status=403)
    for _ in range(4):
        with pytest.raises((RequestError, SourceError)):
            await rig.fetch()  # 同一个网址, 换指纹重发多次
    assert [rig.router.account_wait(key) for key in ("javdb", "javdb@b")] == [0, 0]
    with account_bound("javdb@b"):
        for page in ("v/1", "v/2"):
            with pytest.raises((RequestError, SourceError)):
                await rig.client.get_html(f"https://{HOST}/{page}")
    assert rig.router.account_wait("javdb@b") == pytest.approx(BLOCK_LADDER[0])
    assert rig.router.account_wait("javdb") == 0


@pytest.mark.asyncio
async def test_primary_stuck_at_a_challenge_hands_over_and_rests(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(monkeypatch, {"b": _account()}, use_browser=BrowserMode.OFF)

    def reply(proxy: str | None) -> _StubResponse:
        return _StubResponse(status=403, headers=CHALLENGE) if proxy == MAIN_EXIT else _StubResponse(content=OK_PAGE)

    rig.site.reply = reply
    await rig.fetch()
    assert rig.site.proxies()[-2:] == [B_EXIT, B_EXIT]
    sent = len(rig.site.calls)
    await rig.fetch()
    assert rig.site.proxies()[sent:] == [B_EXIT, B_EXIT]  # 歇着的时候不再分给主账号
    rig.now[0] += CHALLENGE_REST_S + 1
    assert rig.picker().pick() is rig.store.get("javdb")


@pytest.mark.asyncio
async def test_pages_of_the_first_attempt_are_dropped_when_the_scrape_is_redone(rig: Rig) -> None:
    main_pages = iter([_StubResponse(content=b"<html>first</html>"), _StubResponse(status=429)])
    rig.site.reply = lambda proxy: next(main_pages) if proxy == MAIN_EXIT else _StubResponse(content=OK_PAGE)
    with collect_details() as collector:
        await rig.fetch()
    assert rig.site.proxies() == [MAIN_EXIT, MAIN_EXIT, B_EXIT, B_EXIT]
    assert [page.body for page in collector.pages] == [OK_PAGE, OK_PAGE]


# ---- 停用、删除、出口失效 ----


def test_removed_account_raises_no_alert_that_cannot_be_cleared(rig: Rig) -> None:
    rig.build({"b": _account(enabled=False)})
    rig.store.trip_login("javdb@b")
    rig.store.suspend("javdb@b", rig.wall[0] + 3600)
    assert rig.lost == [] and rig.suspended == []
    rig.build({"b": _account()})  # 再启用: 状态还在, 这时才告警
    assert rig.lost == [("javdb@b", True)] and rig.suspended == [("javdb@b", rig.wall[0] + 3600)]


def test_reenabled_account_continues_and_a_recreated_one_starts_fresh(rig: Rig) -> None:
    session = rig.store.get("javdb@b")
    assert session is not None
    session.hits.append(rig.wall[0])
    rig.monkeypatch.setattr(rig.store, "_min_interval", 60)
    with account_bound("javdb@b"):
        for value in ("B-NEW", "B-NEWER"):  # 第二个还没到写盘间隔, 停用时还没写回设置
            rig.store.observe(f"https://{HOST}/", rig.store.next_seq(), [f"_jdb_session={value}; path=/"])
    assert rig.writes[-1] == ("javdb@b", {LOGIN: "B-FAKE", "_jdb_session": "B-NEW"})
    rig.build({"b": _account(enabled=False, cookie={LOGIN: "B-FAKE", "_jdb_session": "B-NEW"})})
    rig.store.flush()
    assert rig.writes[-1] == ("javdb@b", {LOGIN: "B-FAKE", "_jdb_session": "B-NEWER"})
    rig.build({"b": _account(cookie={LOGIN: "B-FAKE", "_jdb_session": "B-NEWER"})})
    assert rig.store.budget_status("javdb@b") == (1, 1)
    assert rig.store.get("javdb@b") is session and session.values["_jdb_session"] == "B-NEWER"

    rig.store.suspend("javdb@b", rig.wall[0] + 3600)
    rig.build({})
    rig.build({"b": _account("OTHER")})
    fresh = rig.store.get("javdb@b")
    assert fresh is not None and fresh is not session and fresh.values[LOGIN] == "OTHER-FAKE"
    assert rig.store.suspension("javdb@b") is None and rig.store.budget_status("javdb@b") == (0, 0)


def test_deleted_account_leaves_no_state_behind(tmp_path: Path) -> None:
    def store() -> SessionStore:
        return SessionStore(state_path=tmp_path / "state.json")

    def sync(target: SessionStore, accounts: dict[str, Any]) -> None:
        cfg = SiteConfig.model_validate({"accounts": accounts})
        target.sync({"javdb": cfg}, {"javdb": frozenset({HOST})}, {"javdb": frozenset({LOGIN})})

    until = time.time() + 3600
    first = store()
    sync(first, {"b": _account()})
    first.suspend("javdb@b", until)
    sync(first, {"b": _account(enabled=False)})
    again = store()  # 重启: 停用的账号状态还在
    sync(again, {"b": _account()})
    assert again.suspension("javdb@b") == until
    sync(again, {})
    last = store()
    sync(last, {"b": _account()})
    assert last.suspension("javdb@b") is None


def test_account_that_cannot_send_does_not_keep_the_site_available(rig: Rig) -> None:
    main, other = rig.store.get("javdb"), rig.store.get("javdb@b")
    assert main is not None and other is not None
    paused = cast("Any", SimpleNamespace(paused=lambda _site: True))
    assert "javdb" not in unavailable_sites_of(rig.store, paused)  # 主账号的浏览器暂停不影响 b
    main.trip_login("logged_out", strong=True)
    assert rig.store.open_accounts("javdb") == [other] and "javdb" not in unavailable_sites_of(rig.store, None)
    rig.health.cool(rig.router.account_exits["javdb@b"], HOST, 600)
    assert rig.store.open_accounts("javdb") == [] and "javdb" in unavailable_sites_of(rig.store, None)
    rig.build({"b": _account(exits=["gone"])})
    assert rig.store.accounts("javdb") == [main] and "javdb" in unavailable_sites_of(rig.store, None)


def test_primary_whose_exit_is_cooling_does_not_keep_the_site_available(rig: Rig) -> None:
    rig.build({"b": _account(daily_limit=1)})
    other = rig.store.get("javdb@b")
    assert other is not None
    other.hits.append(rig.wall[0])
    assert "javdb" not in unavailable_sites_of(rig.store, None)
    rig.health.cool(rig.router.account_exits["javdb"], HOST, 600)
    assert "javdb" in unavailable_sites_of(rig.store, None)


def test_late_answer_for_a_deleted_account_is_not_saved_into_its_namesake(rig: Rig) -> None:
    sent = rig.store.next_seq()
    rig.build({})
    rig.build({"b": _account("OTHER")})
    with account_bound("javdb@b"):
        rig.store.observe(f"https://{HOST}/", sent, ["_jdb_session=B-LATE; path=/"])
        rig.store.trip_login("javdb@b", seq=sent)
    fresh = rig.store.get("javdb@b")
    assert fresh is not None and fresh.values["_jdb_session"] == "OTHER-SESSION" and not fresh.login_lost
    assert rig.writes == []
