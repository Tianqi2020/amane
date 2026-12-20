"""站点会话: Set-Cookie 回写、并发序号、持久化去抖、删除、熔断、按站并发上限. 全部用自造假值与假会话, 不联网."""

from __future__ import annotations

import asyncio
import time
from email.utils import formatdate
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests import Headers

from amane.config import SiteConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE
from amane.net.errors import FailureReason, SourceError
from amane.net.http import RateLimiters, WebClient
from amane.net.site_session import (
    CIRCUIT_OPEN_DETAIL,
    SessionStore,
    SiteSession,
    parse_set_cookie,
    response_set_cookies,
)
from tests.helpers import stub_web_session

HOST = "https://jd.example.test"
URL = f"{HOST}/search?q=x"
OLD, NEW, NEWER = "OLD-FAKE", "NEW-FAKE", "NEWER-FAKE"


def _store(**kw: Any) -> tuple[SessionStore, list[tuple[str, dict[str, str], dict[str, float]]], list[float]]:
    writes: list[tuple[str, dict[str, str], dict[str, float]]] = []
    now = [1000.0]
    kw.setdefault("min_interval", 60.0)
    store = SessionStore(
        persist=lambda s, c, e, _known: writes.append((s, dict(c), dict(e))), clock=lambda: now[0], **kw
    )
    return store, writes, now


def _sync(store: SessionStore, **sites: SiteConfig) -> None:
    store.sync(sites, {s: frozenset({"jd.example.test"}) for s in sites}, {s: frozenset({"sid"}) for s in sites})


class TestParse:
    def test_max_age_wins_over_expires(self) -> None:
        item = parse_set_cookie(f"a={NEW}; Max-Age=100; Expires={formatdate(0, usegmt=True)}", 1000.0)
        assert item is not None and item.value == NEW and item.expires == 1100.0 and not item.delete

    def test_expires_converted_to_timestamp(self) -> None:
        item = parse_set_cookie(f"a={NEW}; Expires={formatdate(2_000_000_000, usegmt=True)}; Path=/", 1000.0)
        assert item is not None and item.expires == pytest.approx(2_000_000_000)

    @pytest.mark.parametrize("attr", ["Max-Age=0", f"Expires={formatdate(1, usegmt=True)}"])
    def test_deletion(self, attr: str) -> None:
        item = parse_set_cookie(f"a=; {attr}", 1000.0)
        assert item is not None and item.delete

    def test_session_cookie_and_domain(self) -> None:
        item = parse_set_cookie(f'a="{NEW}"; Domain=.JD.example.test; HttpOnly', 1000.0)
        assert item is not None and item.expires is None and item.domain == "jd.example.test" and item.value == NEW

    def test_garbage(self) -> None:
        assert parse_set_cookie("nonsense", 0.0) is None


class TestSession:
    def test_newer_sequence_wins_and_older_does_not_overwrite(self) -> None:
        s = SiteSession("jd", {"sid": OLD}, domains=frozenset({"jd.example.test"}))
        c_new = parse_set_cookie(f"sid={NEWER}", 0.0)
        c_old = parse_set_cookie(f"sid={NEW}", 0.0)
        assert c_new and c_old
        assert s.apply([c_new], seq=5)  # 后发出的请求先返回
        assert not s.apply([c_old], seq=3)  # 先发出的请求晚到: 不反向覆盖
        assert s.values["sid"] == NEWER

    def test_delete_leaves_tombstone(self) -> None:
        s = SiteSession("jd", {"sid": OLD}, domains=frozenset({"jd.example.test"}))
        gone = parse_set_cookie("sid=; Max-Age=0", 10.0)
        late = parse_set_cookie(f"sid={NEW}", 10.0)
        assert gone and late
        assert s.apply([gone], seq=4)
        assert "sid" not in s.values
        assert not s.apply([late], seq=2)  # 更旧的下发不能让它复活
        assert "sid" not in s.values

    def test_foreign_domain_attribute_ignored(self) -> None:
        s = SiteSession("jd", {"sid": OLD}, domains=frozenset({"jd.example.test"}))
        item = parse_set_cookie(f"sid={NEW}; Domain=other.test", 0.0)
        assert item and not s.apply([item], seq=1)
        assert s.values == {"sid": OLD}

    def test_session_cookie_drops_expiry_record(self) -> None:
        s = SiteSession("jd", {"sid": OLD}, {"sid": 5.0}, domains=frozenset({"jd.example.test"}))
        item = parse_set_cookie(f"sid={NEW}", 0.0)
        assert item and s.apply([item], seq=1)
        assert s.expires == {}


class TestStore:
    def test_update_applies_to_configured_site_only(self) -> None:
        store, _, _ = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.sync(
            {"jd": SiteConfig(cookie={"sid": OLD}), "other": SiteConfig(cookie={"sid": "OTHER-FAKE"})},
            {"jd": frozenset({"jd.example.test"}), "other": frozenset({"other.test"})},
        )
        store.observe(URL, store.next_seq(), [f"sid={NEW}"])
        jd, other = store.get("jd"), store.get("other")
        assert jd and other and jd.values == {"sid": NEW} and other.values == {"sid": "OTHER-FAKE"}

    def test_site_without_cookie_is_not_tracked(self) -> None:
        store, writes, _ = _store()
        _sync(store, jd=SiteConfig())
        store.observe(URL, store.next_seq(), [f"sid={NEW}"])
        assert store.get("jd").values == {} and writes == []  # type: ignore[union-attr]

    def test_foreign_host_request_does_not_update(self) -> None:
        store, _, _ = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.observe("https://evil.test/", store.next_seq(), [f"sid={NEW}"])
        assert store.get("jd").values == {"sid": OLD}  # type: ignore[union-attr]

    def test_persist_debounced_and_deduplicated(self) -> None:
        store, writes, now = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.observe(URL, store.next_seq(), [f"sid={NEW}"])
        assert [w[1] for w in writes] == [{"sid": NEW}]  # 首次立即写
        store.observe(URL, store.next_seq(), [f"sid={NEWER}"])
        assert len(writes) == 1  # 间隔内只挂起
        now[0] += 30
        store.flush_due()
        assert len(writes) == 1
        now[0] += 31
        store.flush_due()
        assert [w[1] for w in writes] == [{"sid": NEW}, {"sid": NEWER}]
        store.observe(URL, store.next_seq(), [f"sid={NEWER}"])  # 同一个值: 不重复写
        now[0] += 120
        store.flush_due()
        assert len(writes) == 2

    def test_flush_forces_pending_write(self) -> None:
        store, writes, _ = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.observe(URL, store.next_seq(), [f"sid={NEW}"])
        store.observe(URL, store.next_seq(), [f"sid={NEWER}"])
        store.flush()
        assert writes[-1][1] == {"sid": NEWER}

    def test_expiry_is_persisted_as_timestamp_but_server_deletion_is_not(self) -> None:
        """(fork) 服务器删掉设置里已存的 cookie (登出 / 封锁页): 会话不再发送, 设置里照旧保留, 不写空."""
        store, writes, now = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD, "keep": "K-FAKE"}, cookie_expires={"keep": 5000.0}))
        store.observe(URL, store.next_seq(), [f"sid={NEW}; Max-Age=3600"])
        assert writes[-1][2]["sid"] == pytest.approx(time.time() + 3600, abs=5)
        now[0] += 61
        store.observe(URL, store.next_seq(), ["keep=; Max-Age=0"])
        assert store.get("jd").values == {"sid": NEW}  # type: ignore[union-attr]
        assert len(writes) == 1  # 删掉的是设置里已存的项: 不写
        now[0] += 61
        store.observe(URL, store.next_seq(), ["sid=; Max-Age=0", f"new={NEWER}"])
        assert writes[-1][1] == {"sid": NEW, "keep": "K-FAKE", "new": NEWER}
        assert writes[-1][2]["keep"] == 5000.0

    def test_sync_keeps_live_state_unless_settings_changed(self) -> None:
        store, _, _ = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.observe(URL, store.next_seq(), [f"sid={NEW}"])
        _sync(store, jd=SiteConfig(cookie={"sid": NEW}))  # 我们自己写回的: 与已知一致, 保留
        assert store.get("jd").values == {"sid": NEW}  # type: ignore[union-attr]
        store.observe(URL, store.next_seq(), [f"sid={NEWER}"])  # 挂起未写
        _sync(store, jd=SiteConfig(cookie={"sid": NEW}))  # 设置未变: 仍保留内存里更新的值
        assert store.get("jd").values == {"sid": NEWER}  # type: ignore[union-attr]
        _sync(store, jd=SiteConfig(cookie={"sid": "IMPORTED-FAKE"}))  # 用户重新导入: 以设置为准
        assert store.get("jd").values == {"sid": "IMPORTED-FAKE"}  # type: ignore[union-attr]


class TestCircuit:
    def test_trip_only_for_sites_with_cookie_and_release_on_settings_change(self) -> None:
        events: list[tuple[str, bool]] = []
        store, _, _ = _store(on_login_state=lambda s, lost: events.append((s, lost)))
        store.sync(
            {"jd": SiteConfig(cookie={"sid": OLD}), "plain": SiteConfig()},
            {"jd": frozenset({"jd.example.test"}), "plain": frozenset({"plain.test"})},
            {"jd": frozenset({"sid"}), "plain": frozenset({"sid"})},
        )
        store.trip_login("plain", "x")
        store.trip_login("jd", "marker")
        store.trip_login("jd", "again")
        assert store.get("plain").circuit_open() is False  # type: ignore[union-attr]
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]
        assert events == [("jd", True)]
        store.sync(
            {"jd": SiteConfig(cookie={"sid": "NEW-IMPORT-FAKE"}), "plain": SiteConfig()},
            {"jd": frozenset({"jd.example.test"}), "plain": frozenset({"plain.test"})},
            {"jd": frozenset({"sid"}), "plain": frozenset({"sid"})},
        )
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]
        assert events[-1] == ("jd", False)

    def test_manual_retry(self) -> None:
        store, _, _ = _store()
        _sync(store, jd=SiteConfig(cookie={"sid": OLD}))
        store.trip_login("jd")
        assert store.release_login("jd") is True
        assert store.release_login("jd") is False
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]


class _Session:
    """假 curl 会话: 按脚本回应, 记录每次请求带的 cookie."""

    def __init__(self, replies: list[list[str]] | None = None) -> None:
        self.replies = replies or []
        self.sent: list[dict[str, str] | None] = []
        self.in_flight = 0
        self.peak = 0

    async def request(self, method: str, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        self.sent.append(dict(cookies) if cookies else None)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.in_flight -= 1
        headers = Headers([("set-cookie", h) for h in (self.replies.pop(0) if self.replies else [])])
        return SimpleNamespace(status_code=200, headers=headers, history=[], text="<html></html>", url=url)

    async def close(self) -> None:
        return None


def _stack(
    monkeypatch: pytest.MonkeyPatch, session: _Session, cfg: SiteConfig, store: SessionStore, limiters: RateLimiters
) -> HttpClient:
    web = WebClient(limiters=limiters, sessions=store)
    stub_web_session(monkeypatch, web, session)
    store.sync({"jd": cfg}, {"jd": frozenset({"jd.example.test"})})
    return HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE)


@pytest.mark.asyncio
async def test_next_request_carries_cookie_set_by_server(monkeypatch: pytest.MonkeyPatch) -> None:
    store, writes, _ = _store()
    session = _Session(replies=[[f"sid={NEW}; Max-Age=3600; HttpOnly"], []])
    cfg = SiteConfig(cookie={"sid": OLD, "other": "O-FAKE"})
    view = _stack(monkeypatch, session, cfg, store, RateLimiters(default_rate=1000))
    stale_copy = {"sid": OLD, "other": "O-FAKE"}  # 来源实例构造时拷贝的旧值
    await view.get_text(URL, cookies=stale_copy)
    await view.get_text(URL, cookies=stale_copy)
    assert session.sent[0] == {"sid": OLD, "other": "O-FAKE"}
    assert session.sent[1] == {"sid": NEW, "other": "O-FAKE"}
    assert writes and writes[-1][1]["sid"] == NEW  # 已持久化


@pytest.mark.asyncio
async def test_server_deleted_cookie_is_no_longer_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    store, _, _ = _store()
    session = _Session(replies=[["sid=; Max-Age=0"], []])
    view = _stack(monkeypatch, session, SiteConfig(cookie={"sid": OLD, "o": "O-FAKE"}), store, RateLimiters(1000))
    stale_copy = {"sid": OLD, "o": "O-FAKE"}
    await view.get_text(URL, cookies=stale_copy)
    await view.get_text(URL, cookies=stale_copy)
    assert session.sent[1] == {"o": "O-FAKE"}


@pytest.mark.asyncio
async def test_concurrent_old_response_does_not_overwrite(monkeypatch: pytest.MonkeyPatch) -> None:
    """先发出的请求应答晚到: 其 Set-Cookie 比后发出的更旧, 不得覆盖."""
    store, _, _ = _store()
    store.sync({"jd": SiteConfig(cookie={"sid": OLD})}, {"jd": frozenset({"jd.example.test"})})
    first, second = store.next_seq(), store.next_seq()
    store.observe(URL, second, [f"sid={NEWER}"])
    store.observe(URL, first, [f"sid={NEW}"])
    assert store.get("jd").values == {"sid": NEWER}  # type: ignore[union-attr]


def test_response_set_cookies_includes_redirect_hops() -> None:
    hop = SimpleNamespace(headers=Headers([("set-cookie", "a=1")]), url="https://a.test/")
    final = SimpleNamespace(headers=Headers([("set-cookie", "b=2")]), history=[hop], url="https://b.test/")
    assert [h for _, h in response_set_cookies(final)] == ["a=1", "b=2"]


@pytest.mark.asyncio
async def test_per_site_max_concurrency_limits_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = SiteConfig(rate_limit=100, max_concurrency=1)
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    store, _, _ = _store()
    session = _Session()
    view = _stack(monkeypatch, session, cfg, store, limiters)
    await asyncio.gather(*(view.get_text(f"{HOST}/{i}") for i in range(4)))
    assert session.peak == 1

    unlimited = RateLimiters.from_config({}, {"jd": SiteConfig(rate_limit=100)}, {"jd": [HOST]}, default_rate=1000)
    session2 = _Session()
    view2 = _stack(monkeypatch, session2, SiteConfig(rate_limit=100), _store()[0], unlimited)
    await asyncio.gather(*(view2.get_text(f"{HOST}/{i}") for i in range(4)))
    assert session2.peak > 1


@pytest.mark.asyncio
async def test_crawler_skips_requests_when_circuit_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.crawlers.models import SearchQuery
    from amane.crawlers.sites.javdb import JavDBCrawler

    login_wall = '<form class="auth-view"><input type="password"></form>'
    store, _, _ = _store()
    cfg = SiteConfig(cookie={"remember_me_token": OLD}, base_url=HOST)
    session = _Session()

    async def request(method: str, url: str, **kw: Any) -> Any:
        session.sent.append(kw.get("cookies"))
        return SimpleNamespace(status_code=200, headers=Headers(), history=[], text=login_wall, url=url)

    session.request = request  # type: ignore[method-assign]
    view = _stack(monkeypatch, session, cfg, store, RateLimiters(1000))
    crawler = JavDBCrawler(view, cfg)
    query = SearchQuery(number="ABC-123")
    with pytest.raises(SourceError) as first:
        await crawler.fetch(query)
    assert first.value.reason is FailureReason.LOGIN_REQUIRED and first.value.detail != CIRCUIT_OPEN_DETAIL
    sent_before = len(session.sent)
    for _ in range(3):
        with pytest.raises(SourceError) as skipped:
            await crawler.fetch(query)
        assert skipped.value.reason is FailureReason.LOGIN_REQUIRED and skipped.value.detail == CIRCUIT_OPEN_DETAIL
    assert len(session.sent) == sent_before  # 熔断后不再发请求
    # 更新 cookie 设置 (重新同步) 后解除
    store.sync(
        {"jd": SiteConfig(cookie={"remember_me_token": "IMPORTED-FAKE"}, base_url=HOST)},
        {"jd": frozenset({"jd.example.test"})},
    )
    with pytest.raises(SourceError) as again:
        await crawler.fetch(query)
    assert again.value.detail != CIRCUIT_OPEN_DETAIL and len(session.sent) > sent_before


@pytest.mark.asyncio
async def test_circuit_does_not_apply_without_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.crawlers.models import SearchQuery
    from amane.crawlers.sites.javdb import JavDBCrawler

    login_wall = '<form class="auth-view"><input type="password"></form>'
    cfg = SiteConfig(base_url=HOST)
    store, _, _ = _store()
    session = _Session()
    calls: list[str] = []

    async def request(method: str, url: str, **kw: Any) -> Any:
        calls.append(url)
        return SimpleNamespace(status_code=200, headers=Headers(), history=[], text=login_wall, url=url)

    session.request = request  # type: ignore[method-assign]
    view = _stack(monkeypatch, session, cfg, store, RateLimiters(1000))
    crawler = JavDBCrawler(view, cfg)
    for _ in range(2):
        with pytest.raises(SourceError) as exc:
            await crawler.fetch(SearchQuery(number="ABC-123"))
        assert exc.value.detail != CIRCUIT_OPEN_DETAIL
    assert len(calls) == 2
