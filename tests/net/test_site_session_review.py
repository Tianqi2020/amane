"""站点会话的评审修补: 熔断只管登录 cookie 且分强弱信号、重置后旧请求不再生效、写回前比较、逐跳 Set-Cookie、并发名额先于限速许可、发送前取当前 cookie。

cookie 与令牌一律自造假值。
"""

from __future__ import annotations

import asyncio
import tomllib
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests import Headers

from amane.app.runtime import make_cookie_persister
from amane.config import ColdSettings, ConfigManager, HotSettings, SiteConfig
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE
from amane.net.errors import SourceError
from amane.net.http import RateLimiters, WebClient
from amane.net.site_session import SessionStore, SettingsChanged, SiteSession
from tests.helpers import stub_web_session

HOST = "https://jd.example.test"
URL = f"{HOST}/search?q=x"
DOMAINS = {"jd": frozenset({"jd.example.test"})}
LOGGED_IN = '<a href="/users/sign_out">out</a>'
LOGGED_OUT = '<a href="/login">in</a>'


def _view(cfg: SiteConfig, store: SessionStore | None = None) -> tuple[HttpClient, SessionStore]:
    store = store or SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS)
    web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store)
    return HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE), store


class TestEligibility:
    def test_only_non_login_cookies_never_trip(self) -> None:
        view, store = _view(SiteConfig(cookie={"cf_clearance": "CF-FAKE", "over18": "1", "locale": "zh"}))
        for _ in range(5):
            view.trip_login_circuit("scraping.site_config.javdb.cookie", strong=True)
            view._note_login_state(URL, LOGGED_OUT)
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]

    def test_declared_login_cookie_is_required(self) -> None:
        view, store = _view(SiteConfig(cookie={"cf_clearance": "CF-FAKE", "sid": "S-FAKE"}))
        view.trip_login_circuit("x", strong=True)
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]  # probe 声明了名字, sid 不在其中
        view2, store2 = _view(SiteConfig(cookie={"cf_clearance": "CF-FAKE", "_jdb_session": "S-FAKE"}))
        view2.trip_login_circuit("x", strong=True)
        assert store2.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_undeclared_probe_counts_everything_but_known_non_login(self) -> None:
        session = SiteSession("s", {"cf_clearance": "A", "tok": "B"})
        assert session.login_eligible() is True
        assert SiteSession("s", {"cf_clearance": "A"}).login_eligible() is False


class TestSignalStrength:
    def test_strong_signal_trips_at_once(self) -> None:
        view, store = _view(SiteConfig(cookie={"_jdb_session": "S-FAKE"}))
        view.trip_login_circuit("scraping.site_config.javdb.cookie", strong=True)
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_weak_signal_needs_prior_logged_in_or_three_in_a_row(self) -> None:
        view, store = _view(SiteConfig(cookie={"_jdb_session": "S-FAKE"}))
        session = store.get("jd")
        assert session is not None
        view._note_login_state(URL, LOGGED_OUT)
        view._note_login_state(URL, LOGGED_OUT)
        assert session.circuit_open() is False  # 没见过已登录: 两次不够
        view._note_login_state(URL, LOGGED_IN)  # 已登录: 计数清零, 并记下本进程见过
        view._note_login_state(URL, LOGGED_OUT)
        assert session.circuit_open() is True  # 见过已登录之后一次就够

    def test_three_consecutive_logged_out_trip_without_prior_login(self) -> None:
        view, store = _view(SiteConfig(cookie={"_jdb_session": "S-FAKE"}))
        for _ in range(2):
            view._note_login_state(URL, LOGGED_OUT)
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]
        view._note_login_state(URL, LOGGED_OUT)
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_logged_in_page_resets_the_weak_counter(self) -> None:
        view, store = _view(SiteConfig(cookie={"_jdb_session": "S-FAKE"}))
        session = store.get("jd")
        assert session is not None
        session.seen_logged_in = False
        view._note_login_state(URL, LOGGED_OUT)
        view._note_login_state(URL, LOGGED_OUT)
        view._note_login_state(URL, LOGGED_IN)
        assert session.weak_count == 0


class TestFloor:
    def test_old_sequence_ignored_after_reset(self) -> None:
        store = SessionStore(persist=None)
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS)
        old = store.next_seq()
        store.sync({"jd": SiteConfig(cookie={"sid": "IMPORTED-FAKE"})}, DOMAINS)  # 用户重新导入 -> 重置
        store.observe(URL, old, ["sid=STALE-FAKE"])
        store.trip_login("jd", "x", seq=old)
        session = store.get("jd")
        assert session is not None
        assert session.values == {"sid": "IMPORTED-FAKE"} and session.circuit_open() is False
        fresh = store.next_seq()
        store.observe(URL, fresh, ["sid=FRESH-FAKE"])
        store.trip_login("jd", "x", seq=fresh)
        assert session.values == {"sid": "FRESH-FAKE"} and session.circuit_open() is True

    def test_release_also_sets_floor(self) -> None:
        store = SessionStore(persist=None)
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS)
        old = store.next_seq()
        store.trip_login("jd", "x")
        assert store.release_login("jd") is True
        store.trip_login("jd", "x", seq=old)  # 解除之前发出的请求, 晚到的失败不再熔断
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]
        store.trip_login("jd", "x", seq=store.next_seq())
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_crawler_started_before_reset_does_not_retrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """抓取开始后用户导入了新 cookie: 这次抓取撞登录墙的失败属于旧会话, 不得让新会话熔断."""
    from amane.crawlers.models import SearchQuery
    from amane.crawlers.sites.javdb import JavDBCrawler

    login_wall = '<form class="auth-view"><input type="password"></form>'
    cfg = SiteConfig(cookie={"_jdb_session": "OLD-FAKE"}, base_url=HOST)
    store = SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS)
    web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store)
    reply = asyncio.Event()

    class _Sess:
        async def request(self, method: str, url: str, **kw: Any) -> Any:
            await reply.wait()
            return SimpleNamespace(status_code=200, headers=Headers(), history=[], text=login_wall, url=url)

        async def close(self) -> None:
            return None

    stub_web_session(monkeypatch, web, _Sess())
    crawler = JavDBCrawler(HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE), cfg)
    task = asyncio.create_task(crawler.fetch(SearchQuery(number="ABC-123")))
    await asyncio.sleep(0.05)
    store.sync({"jd": SiteConfig(cookie={"_jdb_session": "IMPORTED-FAKE"}, base_url=HOST)}, DOMAINS)
    reply.set()
    with pytest.raises(SourceError):  # 登录墙
        await task
    assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]


class TestWriteBack:
    def _config(self, tmp_path: Any) -> ConfigManager:
        hot = HotSettings.model_validate(
            {"scraping": {"site_config": {"javdb": {"cookie": {"_jdb_session": "OLD-FAKE"}}}}}
        )
        return ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=hot)

    def test_persist_aborts_when_settings_changed_meanwhile(self, tmp_path: Any) -> None:
        config = self._config(tmp_path)
        persist = make_cookie_persister(config)
        config.update({"scraping": {"site_config": {"javdb": {"cookie": {"_jdb_session": "IMPORTED-FAKE"}}}}})
        with pytest.raises(SettingsChanged):
            persist("javdb", {"_jdb_session": "NEW-FAKE"}, {}, ({"_jdb_session": "OLD-FAKE"}, {}))
        assert config.hot.scraping.site_config["javdb"].cookie == {"_jdb_session": "IMPORTED-FAKE"}

    def test_real_write_back_then_rebuild_keeps_circuit_and_session(self, tmp_path: Any) -> None:
        """服务器滚动换发 cookie 并写回设置、``_drop_stale_cookie_expires`` 删掉过期时间后, 重建对齐不得误判成用户导入而重置."""
        config = self._config(tmp_path)
        store = SessionStore(persist=make_cookie_persister(config), min_interval=0.0, clock=lambda: 1e9)
        store.sync(config.hot.scraping.site_config, {"javdb": frozenset({"jd.example.test"})})
        session = store.get("javdb")
        assert session is not None
        session.login_names = frozenset({"_jdb_session"})
        store.trip_login("javdb", "x")
        seq = store.next_seq()
        # 旧值带过期时间, 新值也带 (服务器下发); 写回后设置里实际存的可能与会话里的不同
        store.observe(HOST + "/", seq, ["_jdb_session=NEW-FAKE; Max-Age=3600"])
        assert config.hot.scraping.site_config["javdb"].cookie == {"_jdb_session": "NEW-FAKE"}
        store.sync(config.hot.scraping.site_config, {"javdb": frozenset({"jd.example.test"})})  # 模拟重建对齐
        assert session.values == {"_jdb_session": "NEW-FAKE"}
        assert session.circuit_open() is True  # 没被误判成用户导入而解除
        text = (tmp_path / "config.toml").read_bytes()
        assert tomllib.loads(text.decode())["scraping"]["site_config"]["javdb"]["cookie"] == {
            "_jdb_session": "NEW-FAKE"
        }

    def test_expiry_dropped_by_settings_is_not_mistaken_for_user_import(self, tmp_path: Any) -> None:
        """值变了而过期时间没变: ``_drop_stale_cookie_expires`` 会删掉设置里的过期时间; 以写完后设置里实际的值为准更新基线, 重建对齐不重置."""
        from email.utils import formatdate

        stamp = 4_000_000_000
        hot = HotSettings.model_validate(
            {
                "scraping": {
                    "site_config": {
                        "javdb": {"cookie": {"_jdb_session": "OLD-FAKE"}, "cookie_expires": {"_jdb_session": stamp}}
                    }
                }
            }
        )
        config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=hot)
        store = SessionStore(persist=make_cookie_persister(config), min_interval=0.0, clock=lambda: 1e9)
        domains = {"javdb": frozenset({"jd.example.test"})}
        store.sync(config.hot.scraping.site_config, domains)
        session = store.get("javdb")
        assert session is not None
        session.login_names = frozenset({"_jdb_session"})
        store.trip_login("javdb", "x")
        header = f"_jdb_session=NEW-FAKE; Expires={formatdate(stamp, usegmt=True)}"
        store.observe(HOST + "/", store.next_seq(), [header])
        stored = config.hot.scraping.site_config["javdb"]
        assert stored.cookie == {"_jdb_session": "NEW-FAKE"}
        store.sync(config.hot.scraping.site_config, domains)
        assert session.values == {"_jdb_session": "NEW-FAKE"} and session.circuit_open() is True

    def test_persist_failure_logs_only_exception_type(self) -> None:
        import structlog

        def boom(*_: Any) -> None:
            msg = "SECRET-FAKE-VALUE leaked in message"
            raise RuntimeError(msg)

        store = SessionStore(persist=boom, min_interval=0.0, clock=lambda: 1e9)
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS)
        with structlog.testing.capture_logs() as logs:
            store.observe(URL, store.next_seq(), ["sid=NEW-FAKE"])
        assert any(entry.get("error") == "RuntimeError" for entry in logs)
        assert "SECRET-FAKE-VALUE" not in repr(logs) and not any(entry.get("exc_info") for entry in logs)


class TestPerHop:
    def test_redirect_hops_are_attributed_to_their_own_host(self) -> None:
        store = SessionStore(persist=None)
        store.sync(
            {"jd": SiteConfig(cookie={"sid": "OLD-FAKE"}), "other": SiteConfig(cookie={"sid": "O-FAKE"})},
            {"jd": frozenset({"jd.example.test"}), "other": frozenset({"other.test"})},
        )
        seq = store.next_seq()
        store.observe(
            "https://jd.example.test/a",
            seq,
            [("https://jd.example.test/a", "sid=JD-NEW-FAKE"), ("https://other.test/b", "sid=OTHER-NEW-FAKE")],
        )
        assert store.get("jd").values == {"sid": "JD-NEW-FAKE"}  # type: ignore[union-attr]
        assert store.get("other").values == {"sid": "OTHER-NEW-FAKE"}  # type: ignore[union-attr]

    def test_hop_on_foreign_registered_domain_is_dropped(self) -> None:
        store = SessionStore(persist=None)
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS)
        store.observe(URL, store.next_seq(), [("https://elsewhere.test/x", "sid=EVIL-FAKE")])
        assert store.get("jd").values == {"sid": "OLD-FAKE"}  # type: ignore[union-attr]


class _Slow:
    """假 curl 会话: 记录每次请求开始的时刻, 第一次应答很慢."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.starts: list[float] = []
        self.sent: list[dict[str, str] | None] = []

    async def request(self, method: str, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        loop = asyncio.get_running_loop()
        self.starts.append(loop.time())
        self.sent.append(dict(cookies) if cookies else None)
        if len(self.starts) == 1:
            await asyncio.sleep(self.delay)
        return SimpleNamespace(status_code=200, headers=Headers(), history=[], text="<html></html>", url=url)

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_permit_taken_after_slot_keeps_request_spacing(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发 1、限速每 0.2 秒一次: 慢应答之后排队的两个请求, 开始时刻相隔不小于限速间隔 (许可在占到名额之后才取)."""
    cfg = SiteConfig(rate_limit=5, max_concurrency=1)
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    store = SessionStore(persist=None)
    web = WebClient(limiters=limiters, sessions=store)
    session = _Slow(delay=0.6)
    stub_web_session(monkeypatch, web, session)
    view = HttpClient(web=web, sessions=store)
    await asyncio.gather(*(view.get_text(f"{HOST}/{i}") for i in range(3)))
    gaps = [b - a for a, b in zip(session.starts, session.starts[1:], strict=False)]
    assert gaps[1] >= 0.18  # 第 2、3 个请求开始时刻的间隔 >= 限速间隔 (留一点计时误差)


@pytest.mark.asyncio
async def test_cookie_is_merged_right_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    """排队期间服务器下发了新 cookie: 排队的请求发出时带的是当时的值, 不是调用时算好的旧值."""
    cfg = SiteConfig(cookie={"sid": "OLD-FAKE"}, rate_limit=100, max_concurrency=1)
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    store = SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS)
    web = WebClient(limiters=limiters, sessions=store)
    session = _Slow(delay=0.2)
    stub_web_session(monkeypatch, web, session)
    view = HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST])
    first = asyncio.create_task(view.get_text(f"{HOST}/1"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(view.get_text(f"{HOST}/2"))  # 排队等名额
    await asyncio.sleep(0.05)
    store.observe(HOST + "/", store.next_seq(), ["sid=NEW-FAKE"])  # 排队期间下发新值
    await asyncio.gather(first, second)
    assert session.sent[0] == {"sid": "OLD-FAKE"}
    assert session.sent[1] == {"sid": "NEW-FAKE"}
