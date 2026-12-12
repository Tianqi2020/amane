"""账号停用、请求预算与拟人节奏: 停用页解析 (含时区)、熔断到期前跳过 / 重启后仍有效 / 到期后探测、导入 cookie 不解除、
预算到上限跳过且不记失败、计数跨重启、已知详情地址只发 1 次请求、带抖动的限速器.

cookie 一律自造假值; 状态文件放 pytest 的临时目录.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from curl_cffi.requests import Headers

from amane.config import SiteConfig
from amane.crawlers.base import guard_site_access
from amane.crawlers.http import HttpClient
from amane.crawlers.login_probe import detect_suspension
from amane.crawlers.models import FetchOptions, SearchQuery
from amane.crawlers.sites.javdb import JAVDB_LOGIN_PROBE, JavDBCrawler
from amane.net.errors import FailureReason, SourceError
from amane.net.http import RateLimiters, SpacedLimiter, WebClient
from amane.net.site_session import (
    ACCOUNT_SUSPENDED_DETAIL,
    BUDGET_EXHAUSTED_DETAIL,
    DEFAULT_SUSPEND_SECONDS,
    PROBE_TIMEOUT,
    STATE_FILE,
    SessionStore,
)
from tests.helpers import stub_web_session

if TYPE_CHECKING:
    from pathlib import Path

HOST = "https://jd.example.test"
DOMAINS = {"jd": frozenset({"jd.example.test"})}
NAMES = {"jd": frozenset({"remember_me_token"})}
COOKIE = {"remember_me_token": "FAKE-TOKEN"}

SUSPENDED = (
    "<html><body><div>帳號已被臨時停用：系統檢測到該帳號的瀏覽速度遠超正常用戶，判定為異常採集行為。"
    "將於 2026-12-13 12:02 (UTC+08:00) 自動恢復。</div>"
    '<a href="/login">登入</a><form class="auth-view"><input type="password"></form></body></html>'
)
UNTIL = datetime(2026, 12, 13, 4, 2, tzinfo=UTC).timestamp()  # 12:02 (UTC+08:00)
SEARCH = '<a class="box" href="/v/xyz"><div class="video-title"><strong>ABC-123</strong> t</div></a>'
DETAIL = (
    '<a class="button is-white copy-to-clipboard" data-clipboard-text="ABC-123"></a>'
    '<h2 class="title is-4"><strong class="current-title">Title</strong></h2>'
    '<a href="/users/sign_out">out</a>'
)


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestParse:
    def test_traditional_page_with_timezone(self) -> None:
        found = detect_suspension(SUSPENDED, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL

    def test_simplified_and_other_timezones(self) -> None:
        text = "账号已被临时停用。将于 2026-12-13 04:02 (UTC+00:00) 自动恢复"
        found = detect_suspension(text, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL
        west = "帳號已被臨時停用 將於 2026-12-12 23:02 (UTC-05:00) 自動恢復"
        found = detect_suspension(west, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL
        short = "帳號已被臨時停用 將於 2026-12-13 12:02 (UTC+8) 自動恢復"
        found = detect_suspension(short, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL

    def test_english_case_insensitive_and_no_time(self) -> None:
        found = detect_suspension("<p>Your Account has been temporarily suspended.</p>", JAVDB_LOGIN_PROBE)
        assert found is not None and found.until is None

    def test_normal_pages_and_login_walls_are_not_suspension(self) -> None:
        assert detect_suspension(DETAIL, JAVDB_LOGIN_PROBE) is None
        assert detect_suspension('<form class="auth-view"><input type="password"></form>', JAVDB_LOGIN_PROBE) is None


def _store(tmp_path: Path, clock: Clock, *, hourly: int | None = None, daily: int | None = None) -> SessionStore:
    store = SessionStore(persist=None, state_path=tmp_path / STATE_FILE, wall_clock=clock)
    cfg = SiteConfig(cookie=dict(COOKIE), base_url=HOST, hourly_limit=hourly, daily_limit=daily)
    store.sync({"jd": cfg}, DOMAINS, NAMES)
    return store


class TestSuspensionState:
    def test_skips_until_expiry_and_survives_restart(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        assert store.suspend("jd", clock.now + 3600) == clock.now + 3600
        assert store.gate("jd") == (ACCOUNT_SUSPENDED_DETAIL, False)
        restarted = _store(tmp_path, clock)  # 重启: 状态来自数据目录里的文件, 不会又拿账号去撞一次
        assert restarted.gate("jd") == (ACCOUNT_SUSPENDED_DETAIL, False)
        assert restarted.suspension("jd") == clock.now + 3600

    def test_state_file_has_no_cookie_values(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        store.suspend("jd", clock.now + 60)
        assert "FAKE-TOKEN" not in (tmp_path / STATE_FILE).read_text(encoding="utf-8")

    def test_missing_time_defaults_to_a_day(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        assert store.suspend("jd", None) == clock.now + DEFAULT_SUSPEND_SECONDS

    def test_one_probe_after_expiry_then_recovery(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        store.suspend("jd", clock.now + 100)
        clock.now += 101
        assert store.gate("jd") == (None, True)  # 到期后只放一个: 探测
        assert store.gate("jd") == (ACCOUNT_SUSPENDED_DETAIL, False)  # 探测在途, 其余照旧跳过
        store.end_probe("jd")
        assert store.gate("jd") == (None, True)  # 探测没结论 (如网络出错): 下一个再探测
        store.clear_suspension("jd")  # 探测取回正常页面
        assert store.gate("jd") == (None, False)
        assert not json.loads((tmp_path / STATE_FILE).read_text(encoding="utf-8")).get("sites", {}).get("jd")

    def test_lost_probe_does_not_block_forever(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        store.suspend("jd", clock.now + 10)
        clock.now += 11
        assert store.gate("jd") == (None, True)
        clock.now += PROBE_TIMEOUT + 1
        assert store.gate("jd") == (None, True)

    def test_probe_hits_suspension_again_and_recircuits_with_new_time(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        store.suspend("jd", clock.now + 10)
        clock.now += 11
        assert store.gate("jd")[1] is True
        assert store.suspend("jd", clock.now + 7200) == clock.now + 7200
        assert store.gate("jd") == (ACCOUNT_SUSPENDED_DETAIL, False)
        assert store.suspension("jd") == clock.now + 7200

    def test_importing_cookies_does_not_release_suspension(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        store.suspend("jd", clock.now + 3600)
        store.sync({"jd": SiteConfig(cookie={"remember_me_token": "NEW-FAKE"}, base_url=HOST)}, DOMAINS, NAMES)
        store.release_login("jd")  # 导入 / 测试登录成功走的就是这两条
        assert store.gate("jd") == (ACCOUNT_SUSPENDED_DETAIL, False)

    def test_suspension_notifies_listener(self, tmp_path: Path) -> None:
        clock = Clock()
        events: list[tuple[str, float | None]] = []
        store = SessionStore(persist=None, wall_clock=clock, on_suspension=lambda s, u: events.append((s, u)))
        store.sync({"jd": SiteConfig(cookie=dict(COOKIE), base_url=HOST)}, DOMAINS, NAMES)
        store.suspend("jd", clock.now + 60)
        store.clear_suspension("jd")
        assert events == [("jd", clock.now + 60), ("jd", None)]


class TestBudget:
    def test_hourly_limit_skips_and_window_rolls(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=3)
        for _ in range(3):
            assert store.gate("jd") == (None, False)
            store.record_request("jd.example.test")
            clock.now += 60
        assert store.gate("jd") == (BUDGET_EXHAUSTED_DETAIL, False)
        clock.now += 3600  # 最早的一次已滑出窗口
        assert store.gate("jd") == (None, False)

    def test_daily_limit(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, daily=5)
        for _ in range(5):
            store.record_request("jd.example.test")
            clock.now += 4000  # 每小时不到 1 次, 但一天内攒满
        assert store.gate("jd") == (BUDGET_EXHAUSTED_DETAIL, False)
        clock.now += 86400
        assert store.gate("jd") == (None, False)

    def test_counts_survive_restart(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=2)
        store.record_request("jd.example.test")
        store.record_request("jd.example.test")
        restarted = _store(tmp_path, clock, hourly=2)
        assert restarted.budget_status("jd") == (2, 2)
        assert restarted.gate("jd") == (BUDGET_EXHAUSTED_DETAIL, False)

    def test_unlimited_by_default_and_zero_means_unlimited(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=0, daily=0)
        for _ in range(50):
            store.record_request("jd.example.test")
        assert store.gate("jd") == (None, False)
        assert store.budget_status("jd") == (0, 0)  # 没设上限的站不记数

    def test_other_hosts_do_not_count(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=1)
        store.record_request("c0.jdbstatic.com")  # 图床不属于站点域名
        assert store.gate("jd") == (None, False)

    def test_guard_raises_frozen_outcomes(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=1)
        cfg = SiteConfig(cookie=dict(COOKIE), base_url=HOST, hourly_limit=1)
        client = HttpClient(web=WebClient(limiters=RateLimiters(default_rate=1000), sessions=store), sessions=store)
        view = client.for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE)
        store.record_request("jd.example.test")
        with pytest.raises(SourceError) as budget:
            guard_site_access(view, HOST)
        assert budget.value.reason is FailureReason.RATE_LIMITED and budget.value.detail == BUDGET_EXHAUSTED_DETAIL
        assert store.get("jd").circuit_open() is False  # type: ignore[union-attr]  # 预算不熔断
        store.suspend("jd", clock.now + 60)
        with pytest.raises(SourceError) as suspended:
            guard_site_access(view, HOST)
        assert suspended.value.reason is FailureReason.ACCOUNT_SUSPENDED
        assert suspended.value.detail == ACCOUNT_SUSPENDED_DETAIL  # 停用优先于预算


async def _noop() -> None:
    return None


class _Sess:
    """按路径给页面的连接桩; 记下每次请求."""

    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = pages
        self.urls: list[str] = []

    async def request(self, method: str, url: str, **kw: Any) -> Any:
        self.urls.append(url)
        path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
        status, text = self.pages.get(path.split("?")[0], (404, ""))
        return SimpleNamespace(
            status_code=status,
            headers=Headers(),
            history=[],
            text=text,
            url=url,
            content=text.encode(),
            quit_now=None,
            aclose=_noop,
        )

    async def close(self) -> None:
        return None


def _crawler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sess: _Sess, clock: Clock, limits: dict[str, int] | None = None
) -> tuple[JavDBCrawler, SessionStore]:
    cfg = SiteConfig.model_validate({"cookie": dict(COOKIE), "base_url": HOST, **(limits or {})})
    store = SessionStore(persist=None, state_path=tmp_path / STATE_FILE, wall_clock=clock)
    store.sync({"jd": cfg}, DOMAINS, NAMES)
    web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store, max_retries=0)
    stub_web_session(monkeypatch, web, sess)
    view = HttpClient(web=web, sessions=store).for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE)
    return JavDBCrawler(view, cfg), store


@pytest.mark.asyncio
async def test_suspended_page_trips_before_login_wall_and_later_fetches_send_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """停用页带登录表单: 不当登录失效 (不熔断登录), 记下恢复时间; 之后到期前整站跳过, 一个请求也不发."""
    clock = Clock(UNTIL - 3600)
    sess = _Sess({"/search": (200, SUSPENDED)})
    crawler, store = _crawler(monkeypatch, tmp_path, sess, clock)
    with pytest.raises(SourceError) as first:
        await crawler.fetch(SearchQuery(number="ABC-123"))
    assert first.value.reason is FailureReason.ACCOUNT_SUSPENDED
    session = store.get("jd")
    assert session is not None and session.circuit_open() is False
    assert session.suspended_until == UNTIL
    sent = len(sess.urls)
    for _ in range(3):
        with pytest.raises(SourceError) as skipped:
            await crawler.fetch(SearchQuery(number="ABC-123"))
        assert skipped.value.reason is FailureReason.ACCOUNT_SUSPENDED
        assert skipped.value.detail == ACCOUNT_SUSPENDED_DETAIL
    assert len(sess.urls) == sent


@pytest.mark.asyncio
async def test_probe_after_expiry_recovers_or_recircuits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock = Clock(UNTIL - 60)
    sess = _Sess({"/search": (200, SUSPENDED)})
    crawler, store = _crawler(monkeypatch, tmp_path, sess, clock)
    with pytest.raises(SourceError):
        await crawler.fetch(SearchQuery(number="ABC-123"))
    clock.now = UNTIL + 1
    again = datetime(2026, 12, 14, 4, 2, tzinfo=UTC).timestamp()
    sess.pages["/search"] = (200, SUSPENDED.replace("2026-12-13", "2026-12-14"))
    with pytest.raises(SourceError) as probe:  # 到期后放行的探测又撞停用页: 按新时间重新熔断
        await crawler.fetch(SearchQuery(number="ABC-123"))
    assert probe.value.reason is FailureReason.ACCOUNT_SUSPENDED and probe.value.detail == "suspended"
    assert store.get("jd").suspended_until == again  # type: ignore[union-attr]
    clock.now = again + 1
    sess.pages.update({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})
    found = await crawler.fetch(SearchQuery(number="ABC-123"))  # 探测取回正常页面: 恢复
    assert found is not None
    session = store.get("jd")
    assert session is not None and session.suspended_until is None
    assert store.gate("jd") == (None, False)


@pytest.mark.asyncio
async def test_budget_exhausted_skips_without_request_and_does_not_trip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = Clock()
    sess = _Sess({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})
    crawler, store = _crawler(monkeypatch, tmp_path, sess, clock, {"hourly_limit": 2})
    assert await crawler.fetch(SearchQuery(number="ABC-123")) is not None  # 搜索 + 详情 = 2 次请求
    assert store.budget_status("jd") == (2, 2)
    with pytest.raises(SourceError) as skipped:
        await crawler.fetch(SearchQuery(number="ABC-123"))
    assert skipped.value.reason is FailureReason.RATE_LIMITED and skipped.value.detail == BUDGET_EXHAUSTED_DETAIL
    assert len(sess.urls) == 2
    session = store.get("jd")
    assert session is not None and session.circuit_open() is False and session.suspended_until is None


@pytest.mark.asyncio
async def test_known_detail_url_needs_one_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock = Clock()
    sess = _Sess({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, clock)
    found = await crawler.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/xyz"))
    assert found is not None and found.number == "ABC-123"
    assert sess.urls == [f"{HOST}/v/xyz"]  # 1 次, 没有搜索


@pytest.mark.asyncio
async def test_known_detail_url_falls_back_to_search_on_404_or_wrong_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = Clock()
    sess = _Sess({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})  # /v/gone 不存在 -> 404
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, clock)
    found = await crawler.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/gone"))
    assert found is not None
    assert [u.split(HOST)[1].split("?")[0] for u in sess.urls] == ["/v/gone", "/search", "/v/xyz"]
    other = DETAIL.replace("ABC-123", "XYZ-999")  # 详情页是另一部片
    sess2 = _Sess({"/search": (200, SEARCH), "/v/old": (200, other), "/v/xyz": (200, DETAIL)})
    crawler2, _ = _crawler(monkeypatch, tmp_path, sess2, clock)
    found = await crawler2.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/old"))
    assert found is not None and found.number == "ABC-123"
    assert [u.split(HOST)[1].split("?")[0] for u in sess2.urls] == ["/v/old", "/search", "/v/xyz"]


@pytest.mark.asyncio
async def test_known_url_outside_the_site_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock = Clock()
    sess = _Sess({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, clock)
    await crawler.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url="https://evil.example.test/v/xyz"))
    assert all(u.startswith(HOST) for u in sess.urls) and len(sess.urls) == 2


class TestJitterLimiter:
    @staticmethod
    def _limiter(rng: Any) -> tuple[SpacedLimiter, list[float], Any]:
        now = [0.0]
        waits: list[float] = []

        async def sleep(delay: float) -> None:
            waits.append(delay)
            now[0] += delay

        return SpacedLimiter(0.05, 20, rng=rng, clock=lambda: now[0], sleep=sleep), waits, now

    @pytest.mark.asyncio
    async def test_gap_is_base_plus_uniform_within_range(self) -> None:
        low = SimpleNamespace(uniform=lambda a, b: a)
        limiter, waits, _ = self._limiter(low)
        for _ in range(3):
            await limiter.acquire()
        assert waits == [pytest.approx(20.0), pytest.approx(20.0)]  # 基础间隔 1/0.05 = 20 秒, 没有抖动
        high = SimpleNamespace(uniform=lambda a, b: b)
        limiter, waits, _ = self._limiter(high)
        for _ in range(3):
            await limiter.acquire()
        assert waits == [pytest.approx(40.0), pytest.approx(40.0)]  # 20 + 抖动上限 20

    @pytest.mark.asyncio
    async def test_random_gaps_stay_in_range_and_vary(self) -> None:
        limiter, waits, _ = self._limiter(random.Random(7))
        for _ in range(40):
            await limiter.acquire()
        assert all(20.0 - 1e-9 <= w <= 40.0 + 1e-9 for w in waits)
        assert len({round(w, 3) for w in waits}) > 10  # 不是固定节拍

    @pytest.mark.asyncio
    async def test_concurrent_callers_are_spaced(self) -> None:
        limiter, waits, now = self._limiter(SimpleNamespace(uniform=lambda a, b: a))
        await asyncio.gather(*(limiter.acquire() for _ in range(3)))
        assert now[0] == pytest.approx(40.0) and len(waits) == 2

    def test_from_config_uses_jitter_only_when_configured(self) -> None:
        cfgs = {
            "jd": SiteConfig(rate_limit=0.05, jitter_seconds=20, base_url=HOST),
            "plain": SiteConfig(rate_limit=0.5, base_url="https://plain.example.test"),
        }
        limiters = RateLimiters.from_config({}, cfgs, {"jd": [], "plain": []}, rng=random.Random(1))
        assert isinstance(limiters.get("jd.example.test"), SpacedLimiter)
        assert not isinstance(limiters.get("plain.example.test"), SpacedLimiter)
