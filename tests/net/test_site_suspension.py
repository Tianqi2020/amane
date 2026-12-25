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
    probe_active,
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
TIP = "帳號已被臨時停用：系統檢測到該帳號的瀏覽速度遠超正常用戶，判定為異常採集行為。將於 2026-12-13 12:02 (UTC+08:00) 自動恢復。"
DETAIL = (
    '<a class="button is-white copy-to-clipboard" data-clipboard-text="ABC-123"></a>'
    '<h2 class="title is-4"><strong class="current-title">Title</strong></h2>'
    '<div class="panel-block"><strong>片商:</strong><span class="value"><a href="/makers/1">Studio</a></span></div>'
    '<div class="panel-block"><strong>演員:</strong><span class="value"><a class="actor-female" href="/a/1">Actress</a>'
    "</span></div>"
    '<a href="/users/sign_out">out</a>'
)
THIN_DETAIL = (  # 关键字段 (片商 / 演员) 缺了的页面: 旧地址取到它就退回搜索
    '<a class="button is-white copy-to-clipboard" data-clipboard-text="ABC-123"></a>'
    '<h2 class="title is-4"><strong class="current-title">Title</strong></h2>'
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

    def test_english_needs_a_restore_time_nearby(self) -> None:
        """英文措辞是推断的: 附近解析不出恢复时间不算停用 (免得误熔断); 有恢复时间才算, 且不区分大小写."""
        assert detect_suspension("<p>Your Account has been temporarily suspended.</p>", JAVDB_LOGIN_PROBE) is None
        text = "<p>Your Account has been temporarily suspended until 2026-12-13 12:02 (UTC+08:00).</p>"
        found = detect_suspension(text, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL

    def test_chinese_marker_without_time_still_counts(self) -> None:
        found = detect_suspension("<p>帳號已被臨時停用</p>", JAVDB_LOGIN_PROBE)
        assert found is not None and found.until is None

    def test_time_far_from_the_marker_is_not_used(self) -> None:
        """不再兜底搜整页: 页面别处的日期 (远在 400 个字符之外) 不当恢复时间."""
        far = "<p>帳號已被臨時停用</p>" + "x" * 1000 + "<p>2030-01-01 00:00 (UTC+08:00)</p>"
        found = detect_suspension(far, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until is None

    def test_comment_mentioning_suspension_on_a_normal_page_is_not_suspension(self) -> None:
        from amane.crawlers.sites.javlibrary import JAVLIBRARY_LOGIN_PROBE

        review = f"<div class='review-items'><article><p>{TIP}</p></article></div>"
        assert detect_suspension(DETAIL + review, JAVDB_LOGIN_PROBE) is None
        assert detect_suspension(SEARCH + review, JAVDB_LOGIN_PROBE) is None
        assert detect_suspension(f"{DETAIL}<div id='reviews'>{TIP}</div>", JAVDB_LOGIN_PROBE) is None
        lib_detail = f'<div id="video_title"><h3>t</h3></div><div id="video_comments">{TIP}</div>'
        assert detect_suspension(lib_detail, JAVLIBRARY_LOGIN_PROBE) is None
        assert detect_suspension(SUSPENDED, JAVLIBRARY_LOGIN_PROBE) is not None  # 独立的停用页照常判定

    @pytest.mark.parametrize(
        "container",
        [
            "<div class='modal-card-body intro'>{tip}</div>",
            "<section class='movie-description video-description'>{tip}</section>",
            "<div class='preview-box plot-wrap'>{tip}</div>",
            "<div class='introduction'>{tip}</div>",
        ],
    )
    def test_only_declared_selectors_are_stripped_so_generic_classes_never_hide_a_suspension(
        self, container: str
    ) -> None:
        """M-1: 按站点声明的精确选择器剥容器, intro / description / plot / preview 之类的常见布局 class 不剥; 停用提示在里面也要判停用."""
        found = detect_suspension(container.format(tip=TIP) + SEARCH, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL

    def test_probe_without_declared_selectors_strips_nothing(self) -> None:
        from dataclasses import replace

        bare = replace(JAVDB_LOGIN_PROBE, user_content_selectors=())
        assert detect_suspension(f"<div class='review-items'>{TIP}</div>{DETAIL}", bare) is not None

    def test_tip_in_the_flash_area_of_an_ordinary_search_page_still_counts(self) -> None:
        """M-3: 页面有正常内容 (a.box 搜索结果) 也不豁免: 顶部 flash 区里的停用提示照样判停用."""
        flash = f"<div class='flash notification is-danger'>{TIP}</div>"
        found = detect_suspension(flash + SEARCH, JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL
        found = detect_suspension(f"<body>{flash}<div class='container'>{SEARCH}</div></body>", JAVDB_LOGIN_PROBE)
        assert found is not None and found.until == UNTIL
        # 同一份提示放在声明的评论区里就不算
        assert detect_suspension(f"{SEARCH}<div class='review-items'>{TIP}</div>", JAVDB_LOGIN_PROBE) is None

    def test_resolved_until_is_capped_and_past_times_probe_in_an_hour(self) -> None:
        from amane.net.site_session import MAX_SUSPEND_SECONDS, PAST_SUSPEND_SECONDS, resolve_suspend_until

        now = 1_800_000_000.0
        assert resolve_suspend_until(None, now) == now + DEFAULT_SUSPEND_SECONDS
        assert resolve_suspend_until(now + 3600, now) == now + 3600
        assert resolve_suspend_until(now + 30 * 86400, now) == now + MAX_SUSPEND_SECONDS
        assert resolve_suspend_until(now - 5, now) == now + PAST_SUSPEND_SECONDS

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
    assert sess.urls == [f"{HOST}/v/xyz?locale=zh"]  # 1 次, 没有搜索; 旧地址统一补上 locale=zh


@pytest.mark.asyncio
async def test_known_detail_url_keeps_an_existing_locale(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sess = _Sess({"/search": (200, SEARCH), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, Clock())
    await crawler.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/xyz?locale=en"))
    assert sess.urls == [f"{HOST}/v/xyz?locale=en"]


@pytest.mark.asyncio
async def test_known_detail_url_result_missing_key_fields_falls_back_to_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """旧地址取到的页面缺片商 / 演员 (改版 / 残缺页): 退回搜索, 用搜索命中的完整页面."""
    sess = _Sess({"/search": (200, SEARCH), "/v/old": (200, THIN_DETAIL), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, Clock())
    options = FetchOptions(known_url=f"{HOST}/v/old", known_fields=("title", "actors", "studio"))
    found = await crawler.fetch(SearchQuery(number="ABC-123"), options)
    assert found is not None and found.studio == "Studio" and found.actors
    assert [u.split(HOST)[1].split("?")[0] for u in sess.urls] == ["/v/old", "/search", "/v/xyz"]


@pytest.mark.asyncio
async def test_known_detail_url_result_without_fields_the_old_snapshot_never_had_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """L1: 旧快照本来就没有片商 / 演员 (FC2、素人片): 新结果也没有不算缺, 不退回搜索 (不多发 2 次请求)."""
    sess = _Sess({"/search": (200, SEARCH), "/v/old": (200, THIN_DETAIL), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, Clock())
    found = await crawler.fetch(
        SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/old", known_fields=("title",))
    )
    assert found is not None and found.studio is None
    assert [u.split(HOST)[1].split("?")[0] for u in sess.urls] == ["/v/old"]


@pytest.mark.asyncio
async def test_abandoned_known_url_pages_are_not_captured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """L2: 已知地址被弃用 (退回搜索) 时, 已经截下的旧地址详情页不算这部片的原文, 丢掉; 只留搜索命中的那份详情页."""
    from amane.crawlers.http import collect_details

    sess = _Sess({"/search": (200, SEARCH), "/v/old": (200, THIN_DETAIL), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, Clock())
    options = FetchOptions(known_url=f"{HOST}/v/old", known_fields=("title", "actors", "studio"))
    with collect_details() as collector:
        await crawler.fetch(SearchQuery(number="ABC-123"), options)
    urls = [(page.final_url or page.url).split(HOST)[1].split("?")[0] for page in collector.pages]
    assert "/v/old" not in urls and urls == ["/v/xyz"]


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
        plain = limiters.get("plain.example.test")
        assert plain.time_period == pytest.approx(2.0) and plain.jitter == 0


class _SlowSession:
    """第一个请求卡在门口 (等放行), 之后的立即返回; 记下真正发出的请求."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.urls: list[str] = []

    async def request(self, method: str, url: str, **kw: Any) -> Any:
        self.urls.append(url)
        if len(self.urls) == 1:
            await self.release.wait()
        return SimpleNamespace(status_code=200, headers=Headers(), history=[], text="<html></html>", url=url)

    async def close(self) -> None:
        return None


class TestRequestGate:
    """逐请求闸门: 已占到名额、取到限速许可、马上要发出时再查一次停用与预算; 只有到期后的探测请求能解除停用."""

    @pytest.mark.asyncio
    async def test_queued_request_is_not_sent_once_the_site_is_suspended(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        limiters = RateLimiters.from_config(
            {}, {"jd": SiteConfig(rate_limit=100, max_concurrency=1)}, {"jd": [HOST]}, default_rate=1000
        )
        web = WebClient(limiters=limiters, sessions=store)
        session = _SlowSession()
        stub_web_session(monkeypatch, web, session)
        first = asyncio.create_task(web.get_text(f"{HOST}/a"))
        await asyncio.sleep(0.05)  # 第一个请求占着唯一的名额
        second = asyncio.create_task(web.get_text(f"{HOST}/b"))
        await asyncio.sleep(0.05)  # 第二个在名额前排队
        store.suspend("jd", clock.now + 3600)  # 排队期间站点被停用
        session.release.set()
        await first
        with pytest.raises(SourceError) as skipped:
            await second
        assert skipped.value.reason is FailureReason.ACCOUNT_SUSPENDED
        assert skipped.value.detail == ACCOUNT_SUSPENDED_DETAIL
        assert session.urls == [f"{HOST}/a"]  # 第二个根本没发出去

    @pytest.mark.asyncio
    async def test_budget_used_up_while_queued_stops_the_request(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        clock = Clock()
        store = _store(tmp_path, clock, hourly=1)
        web = WebClient(limiters=RateLimiters(default_rate=1000), sessions=store)
        session = _SlowSession()
        session.release.set()
        stub_web_session(monkeypatch, web, session)
        await web.get_text(f"{HOST}/a")  # 用掉唯一的名额 (记账在真正发出时)
        with pytest.raises(SourceError) as skipped:
            await web.get_text(f"{HOST}/b")
        assert skipped.value.reason is FailureReason.RATE_LIMITED and skipped.value.detail == BUDGET_EXHAUSTED_DETAIL
        assert session.urls == [f"{HOST}/a"]

    def test_expired_suspension_only_lets_the_probe_through(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        until = clock.now + 60
        store.suspend("jd", until)
        assert store.request_gate("jd.example.test") == ACCOUNT_SUSPENDED_DETAIL
        clock.now = until + 1
        assert store.request_gate("jd.example.test") == ACCOUNT_SUSPENDED_DETAIL  # 到期了, 但不是探测请求: 照样不放行
        token = probe_active.set(True)
        try:
            assert store.request_gate("jd.example.test") is None
        finally:
            probe_active.reset(token)

    def test_normal_page_does_not_lift_the_suspension_unless_it_is_the_probe(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        until = clock.now + 60
        store.suspend("jd", until)
        cfg = SiteConfig(cookie=dict(COOKIE), base_url=HOST)
        client = HttpClient(web=WebClient(limiters=RateLimiters(1000), sessions=store), sessions=store)
        view = client.for_source("jd", cfg, [HOST], JAVDB_LOGIN_PROBE)
        view._check_suspension(f"{HOST}/v/x", DETAIL)  # 停用期间来了一张正常页面 (别的渠道 / 缓存): 不解除
        assert store.suspension("jd") == until
        clock.now = until + 1
        view._check_suspension(f"{HOST}/v/x", DETAIL)  # 到期了, 但这不是探测请求: 也不解除
        assert store.get("jd").suspended_until == until  # type: ignore[union-attr]
        token = probe_active.set(True)
        try:
            view._check_suspension(f"{HOST}/v/x", DETAIL)  # 到期后的探测取回正常页面: 解除
        finally:
            probe_active.reset(token)
        assert store.get("jd").suspended_until is None  # type: ignore[union-attr]

    def test_probe_before_expiry_cannot_lift_it_either(self, tmp_path: Path) -> None:
        clock = Clock()
        store = _store(tmp_path, clock)
        until = clock.now + 60
        store.suspend("jd", until)
        token = probe_active.set(True)
        try:
            assert store.confirm_probe("jd") is False
        finally:
            probe_active.reset(token)
        assert store.suspension("jd") == until


class TestStateFile:
    def test_broken_state_file_is_set_aside_not_overwritten(self, tmp_path: Path) -> None:
        path = tmp_path / STATE_FILE
        path.write_text("{ not json", encoding="utf-8")
        clock = Clock()
        store = _store(tmp_path, clock)
        assert store.suspension("jd") is None  # 从空开始
        kept = [p for p in tmp_path.iterdir() if p.name.startswith(f"{STATE_FILE}.bad-")]
        assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{ not json"  # 坏文件改名留存
        store.suspend("jd", clock.now + 60)  # 之后照常保存, 不动留存的那份
        assert path.exists() and kept[0].read_text(encoding="utf-8") == "{ not json"

    def test_wrong_shape_is_also_set_aside(self, tmp_path: Path) -> None:
        (tmp_path / STATE_FILE).write_text('{"sites": [1, 2]}', encoding="utf-8")
        _store(tmp_path, Clock())
        assert any(p.name.startswith(f"{STATE_FILE}.bad-") for p in tmp_path.iterdir())


class TestQueueClock:
    @pytest.mark.asyncio
    async def test_waiting_for_a_slot_is_counted_on_the_queue_clock(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """H3: WebClient 在等并发名额 / 限速许可期间, 当前上下文里的 QueueClock.waited() 增长 (第三段时限据此后移); 排完就停止增长."""
        from amane.crawlers.queue_clock import QueueClock, bind_queue_clock

        store = _store(tmp_path, Clock())
        limiters = RateLimiters.from_config(
            {}, {"jd": SiteConfig(rate_limit=100, max_concurrency=1)}, {"jd": [HOST]}, default_rate=1000
        )
        web = WebClient(limiters=limiters, sessions=store)
        session = _SlowSession()
        stub_web_session(monkeypatch, web, session)
        first = asyncio.create_task(web.get_text(f"{HOST}/a"))
        await asyncio.sleep(0.05)  # 第一个请求占着唯一的名额
        clock = QueueClock()
        with bind_queue_clock(clock):
            second = asyncio.create_task(web.get_text(f"{HOST}/b"))
        await asyncio.sleep(0.25)
        assert clock.queueing and clock.waited() >= 0.2
        session.release.set()
        await asyncio.gather(first, second)
        settled = clock.waited()
        assert not clock.queueing and settled >= 0.2
        await asyncio.sleep(0.05)
        assert clock.waited() == settled


def test_text_right_after_a_comment_container_is_not_swallowed() -> None:
    """评论容器后面紧跟的文字不属于它: 停用提示直接写在评论块后面 (没有自己的容器) 仍判停用."""
    html = f"<body><div class='review-items'>别人的话</div>{TIP}</body>"
    found = detect_suspension(html, JAVDB_LOGIN_PROBE)
    assert found is not None and found.until == UNTIL


@pytest.mark.asyncio
async def test_known_url_page_for_another_number_is_not_captured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """L-1 / L2: 旧地址指向的是另一部片 (番号对不上) 退回搜索时, 已截下的那份详情页丢掉, 只留搜索命中的那份."""
    from amane.crawlers.http import collect_details

    other = DETAIL.replace("ABC-123", "XYZ-999")
    sess = _Sess({"/search": (200, SEARCH), "/v/old": (200, other), "/v/xyz": (200, DETAIL)})
    crawler, _ = _crawler(monkeypatch, tmp_path, sess, Clock())
    with collect_details() as collector:
        found = await crawler.fetch(SearchQuery(number="ABC-123"), FetchOptions(known_url=f"{HOST}/v/old"))
    assert found is not None and found.number == "ABC-123"
    urls = [(page.final_url or page.url).split(HOST)[1].split("?")[0] for page in collector.pages]
    assert urls == ["/v/xyz"]
