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


NAMES = {"jd": frozenset({"remember_me_token", "_jdb_session", "sid"})}


def _view(cfg: SiteConfig, store: SessionStore | None = None) -> tuple[HttpClient, SessionStore]:
    store = store or SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS, NAMES)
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
        view, store = _view(SiteConfig(cookie={"cf_clearance": "CF-FAKE", "other": "S-FAKE"}))
        view.trip_login_circuit("x", strong=True)
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]  # 声明的名字一个都没配
        view2, store2 = _view(SiteConfig(cookie={"cf_clearance": "CF-FAKE", "remember_me_token": "S-FAKE"}))
        view2.trip_login_circuit("x", strong=True)
        assert store2.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_site_without_declared_names_is_never_in_the_circuit(self) -> None:
        """probe 没声明登录 cookie 名的站 (如 javlibrary) 一律不纳入熔断, 配了杂项 cookie 也一样."""
        assert SiteSession("s", {"timezone": "A", "_ga": "B", "session": "C"}).login_eligible() is False

    def test_javlibrary_with_misc_cookies_survives_many_anonymous_pages(self) -> None:
        from amane.crawlers.sites.javlibrary import JAVLIBRARY_LOGIN_PROBE

        cfg = SiteConfig(cookie={"timezone": "-480", "_ga": "GA-FAKE"})
        store = SessionStore(persist=None)
        store.sync({"jl": cfg}, {"jl": frozenset({"jl.example.test"})}, {})  # javlibrary 的 probe 不声明名字
        web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store)
        view = HttpClient(web=web, sessions=store).for_source(
            "jl", cfg, ["https://jl.example.test"], JAVLIBRARY_LOGIN_PROBE
        )
        for _ in range(10):
            view._note_login_state("https://jl.example.test/cn/", '<a href="login.php">login</a>')
            view.trip_login_circuit("login_required", strong=True)
        assert store.get("jl").circuit_open() is False  # type: ignore[union-attr]


class TestSignalStrength:
    def test_strong_signal_trips_at_once(self) -> None:
        view, store = _view(SiteConfig(cookie={"remember_me_token": "S-FAKE"}))
        view.trip_login_circuit("scraping.site_config.javdb.cookie", strong=True)
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_weak_signal_needs_prior_logged_in_or_three_in_a_row(self) -> None:
        view, store = _view(SiteConfig(cookie={"remember_me_token": "S-FAKE"}))
        session = store.get("jd")
        assert session is not None
        view._note_login_state(URL, LOGGED_OUT)
        view._note_login_state(URL, LOGGED_OUT)
        assert session.circuit_open() is False  # 没见过已登录: 两次不够
        view._note_login_state(URL, LOGGED_IN)  # 已登录: 计数清零, 并记下本进程见过
        view._note_login_state(URL, LOGGED_OUT)
        assert session.circuit_open() is True  # 见过已登录之后一次就够

    def test_three_consecutive_logged_out_trip_without_prior_login(self) -> None:
        view, store = _view(SiteConfig(cookie={"remember_me_token": "S-FAKE"}))
        for _ in range(2):
            view._note_login_state(URL, LOGGED_OUT)
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]
        view._note_login_state(URL, LOGGED_OUT)
        assert store.get("jd").circuit_open() is True  # type: ignore[union-attr]

    def test_logged_in_page_resets_the_weak_counter(self) -> None:
        view, store = _view(SiteConfig(cookie={"remember_me_token": "S-FAKE"}))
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
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS, NAMES)
        old = store.next_seq()
        store.sync({"jd": SiteConfig(cookie={"sid": "IMPORTED-FAKE"})}, DOMAINS, NAMES)  # 用户重新导入 -> 重置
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
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS, NAMES)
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
    cfg = SiteConfig(cookie={"remember_me_token": "OLD-FAKE"}, base_url=HOST)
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
    store.sync({"jd": SiteConfig(cookie={"remember_me_token": "IMPORTED-FAKE"}, base_url=HOST)}, DOMAINS)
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
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS, NAMES)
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
        store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS, NAMES)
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
    # 第 3 个请求: 不早于慢应答结束 (0.6 秒) 之后再过一个限速间隔 (留一点计时误差). 对第 1 个比, 第 2 个启动得晚不影响.
    assert session.starts[2] - session.starts[0] >= 0.6 + 0.18, session.starts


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


@pytest.mark.asyncio
async def test_reset_keeps_stale_so_old_crawler_copy_is_filtered(monkeypatch: pytest.MonkeyPatch) -> None:
    """导入前构造的 ``Crawler.cookies`` (旧 worker 里的实例) 在导入后发请求: 实际发出的是导入后的值."""
    cfg = SiteConfig(cookie={"sid": "OLD-FAKE", "o": "O-FAKE"})
    store = SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS, NAMES)
    web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store)
    session = _Slow(delay=0)
    stub_web_session(monkeypatch, web, session)
    view = HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST])
    old_copy = {"sid": "OLD-FAKE", "o": "O-FAKE"}  # 来源实例构造时拷贝的旧值
    store.sync({"jd": SiteConfig(cookie={"sid": "IMPORTED-FAKE", "o": "O-FAKE"})}, DOMAINS, NAMES)  # 用户导入 -> reset
    await view.get_text(URL, cookies=old_copy)
    assert session.sent[-1] == {"sid": "IMPORTED-FAKE", "o": "O-FAKE"}


class _Seq:
    """假会话: 第 1 个请求慢; 第 2 个应答带 Set-Cookie."""

    def __init__(self) -> None:
        self.n = 0

    async def request(self, method: str, url: str, **_: Any) -> Any:
        self.n += 1
        mine = self.n
        if mine == 1:
            await asyncio.sleep(0.2)
        headers = Headers([("set-cookie", "sid=ROLLED-FAKE")] if mine == 2 else [])
        return SimpleNamespace(status_code=200, headers=headers, history=[], text="<html></html>", url=url)

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_request_queued_before_import_sends_after_it_and_its_set_cookie_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """序号在占到名额后才领: 导入前就在排队的请求, 导入后发出时序号比下限大, 应答里的 Set-Cookie 被接受."""
    cfg = SiteConfig(cookie={"sid": "OLD-FAKE"}, rate_limit=100, max_concurrency=1)
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    store = SessionStore(persist=None)
    store.sync({"jd": cfg}, DOMAINS, NAMES)
    web = WebClient(limiters=limiters, sessions=store)
    stub_web_session(monkeypatch, web, _Seq())
    view = HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST])
    first = asyncio.create_task(view.get_text(f"{HOST}/1"))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(view.get_text(f"{HOST}/2"))  # 排队
    await asyncio.sleep(0.05)
    store.sync({"jd": SiteConfig(cookie={"sid": "IMPORTED-FAKE"})}, DOMAINS, NAMES)  # 导入 -> 下限
    await asyncio.gather(first, second)
    assert store.get("jd").values == {"sid": "ROLLED-FAKE"}  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_manual_release_does_not_floor_cookie_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    """``release_login`` 只给登录信号设下限: 解除之前发出的请求, 它的 Set-Cookie 仍被接受."""
    store = SessionStore(persist=None)
    store.sync({"jd": SiteConfig(cookie={"sid": "OLD-FAKE"})}, DOMAINS, NAMES)
    before = store.next_seq()
    store.trip_login("jd", "x")
    store.release_login("jd")
    store.observe(URL, before, ["sid=ROLLED-FAKE"])
    assert store.get("jd").values == {"sid": "ROLLED-FAKE"}  # type: ignore[union-attr]
    store.trip_login("jd", "x", seq=before)
    assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]  # 登录信号仍受下限约束


class _Flaky:
    """假会话: 第 1 次 429, 之后 200; 记录每次开始的时刻."""

    def __init__(self) -> None:
        self.starts: list[float] = []

    async def request(self, method: str, url: str, **_: Any) -> Any:
        self.starts.append(asyncio.get_running_loop().time())
        status = 429 if len(self.starts) == 1 else 200

        async def aclose() -> None:
            return None

        return SimpleNamespace(
            status_code=status,
            headers=Headers(),
            history=[],
            text="<html></html>",
            url=url,
            quit_now=None,
            aclose=aclose,
        )

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_retry_after_429_waits_for_a_fresh_rate_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    import amane.net.http as http_module

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(http_module.asyncio, "sleep", no_sleep)  # 跳过退避等待, 只看限速许可
    cfg = SiteConfig(rate_limit=5)  # 每 0.2 秒一次
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    web = WebClient(limiters=limiters, sessions=SessionStore(persist=None))
    session = _Flaky()
    stub_web_session(monkeypatch, web, session)
    await web.get_text(f"{HOST}/x")
    assert len(session.starts) == 2
    assert session.starts[1] - session.starts[0] >= 0.18


@pytest.mark.asyncio
async def test_browser_render_respects_max_concurrency() -> None:
    from amane.enums import BrowserMode

    cfg = SiteConfig(rate_limit=100, max_concurrency=1, use_browser=BrowserMode.ALWAYS)
    limiters = RateLimiters.from_config({}, {"jd": cfg}, {"jd": [HOST]}, default_rate=1000)
    web = WebClient(limiters=limiters, sessions=SessionStore(persist=None))

    class _Browser:
        def __init__(self) -> None:
            self.in_flight = 0
            self.peak = 0

        def has_usable_backend(self, backend: Any = None) -> bool:
            return True

        async def get_page(self, url: str, **_: Any) -> tuple[str, None]:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            await asyncio.sleep(0.05)
            self.in_flight -= 1
            return "<html>ok</html>", None

    browser = _Browser()
    view = HttpClient(web=web, browser=browser).for_source("jd", cfg, [HOST])  # type: ignore[arg-type]
    await asyncio.gather(*(view.get_html(f"{HOST}/{i}") for i in range(4)))
    assert browser.peak == 1
