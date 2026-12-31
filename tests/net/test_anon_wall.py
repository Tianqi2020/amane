"""匿名登录墙暂停: 没配登录 Cookie 的站在搜索页连续撞墙到阈值就暂停整站, 冷却后探测恢复."""

from __future__ import annotations

import time

import pytest
from structlog.testing import capture_logs

from amane.crawlers.base import anon_site, guard_site_access, login_wall_error, note_login_failure, note_search_page_ok
from amane.crawlers.models import SearchQuery
from amane.net.anon_wall import ANON_WALL_DETAIL, SKIP_DETAILS_ALL, AnonWallRegistry, anon_walls
from amane.net.errors import FailureReason, SourceError


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _registry(threshold: int = 3, cooldown: int = 30) -> tuple[AnonWallRegistry, _Clock]:
    clock = _Clock()
    return AnonWallRegistry(threshold=threshold, cooldown_minutes=cooldown, clock=clock), clock


def test_pauses_after_consecutive_walls_and_reports_status() -> None:
    reg, clock = _registry()
    assert [reg.note_wall("javdb") for _ in range(3)] == [False, False, True]
    assert reg.gate("javdb") == ANON_WALL_DETAIL
    (status,) = reg.status()
    assert status.paused and status.reason == "anonymous_login_wall"
    assert status.since == clock.now and status.until == clock.now + 30 * 60 and status.pauses == 1


def test_a_normal_search_page_resets_the_streak() -> None:
    reg, _ = _registry()
    reg.note_wall("javdb")
    reg.note_wall("javdb")
    reg.note_clear("javdb")
    assert reg.note_wall("javdb") is False
    assert reg.gate("javdb") is None


def test_cooldown_expiry_lets_one_probe_through_and_a_wall_repauses_at_once() -> None:
    reg, clock = _registry()
    for _ in range(3):
        reg.note_wall("javdb")
    clock.now += 31 * 60
    assert reg.gate("javdb") is None  # 探测
    assert reg.gate("javdb") == ANON_WALL_DETAIL  # 探测在途, 其余继续拦
    assert reg.note_wall("javdb") is True  # 探测撞墙: 马上重新暂停
    assert reg.gate("javdb") == ANON_WALL_DETAIL
    clock.now += 31 * 60
    assert reg.gate("javdb") is None
    reg.note_clear("javdb")
    assert reg.gate("javdb") is None and not reg.status()[0].paused


def test_a_normal_page_during_the_cooldown_does_not_resume() -> None:
    """暂停前就发出、暂停期间才回来的正常搜索页不是探测."""
    reg, clock = _registry()
    for _ in range(3):
        reg.note_wall("javdb")
    clock.now += 60
    reg.note_clear("javdb")
    assert reg.gate("javdb") == ANON_WALL_DETAIL


def test_probe_without_verdict_frees_the_probe_slot() -> None:
    reg, clock = _registry()
    for _ in range(3):
        reg.note_wall("javdb")
    clock.now += 31 * 60
    assert reg.gate("javdb") is None
    reg.end_probe("javdb")
    assert reg.gate("javdb") is None


def test_threshold_and_cooldown_are_configurable() -> None:
    reg, clock = _registry()
    reg.configure(2, 5)
    assert [reg.note_wall("s") for _ in range(2)] == [False, True]
    assert reg.status()[0].until == clock.now + 5 * 60 and reg.status()[0].threshold == 2


def test_skip_details_include_the_wall_pause() -> None:
    assert ANON_WALL_DETAIL in SKIP_DETAILS_ALL and "circuit_open" in SKIP_DETAILS_ALL


class _Client:
    def __init__(self, name: str | None, anonymous: bool) -> None:
        self.source_name = name
        self._anonymous = anonymous
        self.tripped = 0

    def is_anonymous(self) -> bool:
        return self._anonymous

    def access_gate(self) -> tuple[str | None, bool]:
        return None, False

    def trip_login_circuit(self, *a: object, **k: object) -> None:
        self.tripped += 1


@pytest.fixture(autouse=True)
def _fresh_registry():
    anon_walls().reset()
    anon_walls().configure(3, 30)
    yield
    anon_walls().reset()
    anon_walls().configure(3, 30)


def test_search_walls_pause_an_anonymous_site_and_gate_blocks_requests() -> None:
    client = _Client("javdb", True)
    with capture_logs() as logs:
        for _ in range(3):
            note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert [r for r in logs if r["event"] == "site paused: anonymous login wall"]
    with pytest.raises(SourceError) as info:
        guard_site_access(client, "https://x/")  # type: ignore[arg-type]
    assert info.value.reason is FailureReason.LOGIN_REQUIRED and info.value.detail == ANON_WALL_DETAIL


def test_detail_page_walls_are_not_counted() -> None:
    client = _Client("javdb", True)
    for _ in range(10):
        note_login_failure(client, login_wall_error(url="u", detail="d", page="detail"))  # type: ignore[arg-type]
    assert guard_site_access(client, "https://x/") is False  # type: ignore[arg-type]
    assert anon_walls().status() == []


def test_sites_with_login_cookies_are_left_to_the_login_circuit() -> None:
    client = _Client("javdb", False)
    assert anon_site(client) is None  # type: ignore[arg-type]
    note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert client.tripped == 1 and anon_walls().status() == []


def test_note_search_page_ok_clears_the_streak() -> None:
    client = _Client("javdb", True)
    for _ in range(2):
        note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    note_search_page_ok(client)  # type: ignore[arg-type]
    note_login_failure(client, login_wall_error(url="u", detail="d", page="search"))  # type: ignore[arg-type]
    assert guard_site_access(client, "https://x/") is False  # type: ignore[arg-type]


# --- 探测位必须在每条出路上释放 (审核 M3) ---


class _Web:
    async def get_text(self, *a: object, **k: object) -> str:
        return ""


def _paused_site(site: str = "javdb") -> _Clock:
    """让 ``site`` 暂停并越过冷却, 返回时钟 (之后下一个请求就是探测)."""
    clock = _Clock()
    anon_walls().clock = clock
    anon_walls().configure(1, 30)
    anon_walls().note_wall(site)
    clock.now += 31 * 60
    return clock


@pytest.fixture(autouse=True)
def _restore_clock():
    yield
    anon_walls().clock = time.time


def _crawler(fetch_impl):
    from amane.config import SiteConfig
    from amane.crawlers.base import Crawler, CrawlerProfile
    from amane.crawlers.http import HttpClient

    class _C(Crawler):
        @classmethod
        def profile(cls) -> CrawlerProfile:
            return CrawlerProfile(name="javdb", base_url="https://x.test")

        async def _fetch(self, query, options=None):  # type: ignore[no-untyped-def]
            return await fetch_impl()

        async def _search(self, query, options=None):  # type: ignore[no-untyped-def]
            return None

        async def _scrape(self, url, options=None):  # type: ignore[no-untyped-def]
            return await fetch_impl()

    client = HttpClient(web=_Web()).for_source("javdb", SiteConfig(), ["https://x.test"])  # type: ignore[arg-type]
    return _C(client, SiteConfig())


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["none", "network", "http5xx", "ok"])
async def test_probe_slot_is_released_when_the_probe_gives_no_search_verdict(outcome: str) -> None:
    """冷却到期后的探测请求走已知详情页 / 超时 / 5xx / 没搜到时, 不调 note_wall 也不调 note_clear, 探测位也要还回去."""
    _paused_site()

    async def impl():  # type: ignore[no-untyped-def]
        if outcome == "network":
            raise SourceError(FailureReason.NETWORK, url="u")
        if outcome == "http5xx":
            raise SourceError(FailureReason.SERVER_ERROR, url="u")
        return

    crawler = _crawler(impl)
    query = SearchQuery(number="AAA-001")
    for _ in range(2):  # 第一次占探测位, 结束后第二次还能再探 (而不是被冻结)
        try:
            await crawler.fetch(query)
        except SourceError as exc:
            assert exc.detail != ANON_WALL_DETAIL
    st = anon_walls()._sites["javdb"]
    assert st.probing is False


@pytest.mark.asyncio
async def test_probe_slot_is_released_for_pinned_fetch() -> None:
    _paused_site()

    async def impl():  # type: ignore[no-untyped-def]
        raise SourceError(FailureReason.NETWORK, url="u")

    crawler = _crawler(impl)
    with pytest.raises(SourceError):
        await crawler.fetch_pinned("https://x.test/v/1")
    assert anon_walls()._sites["javdb"].probing is False
    with pytest.raises(SourceError) as info:
        await crawler.fetch_pinned("https://x.test/v/1")  # 下一个请求能再探, 不是被 ANON_WALL 冻结
    assert info.value.detail != ANON_WALL_DETAIL


def test_guard_reports_the_probe_slot_and_blocks_a_second_request() -> None:
    from amane.config import SiteConfig
    from amane.crawlers.http import HttpClient

    _paused_site()
    client = HttpClient(web=_Web()).for_source("javdb", SiteConfig(), ["https://x.test"])  # type: ignore[arg-type]
    assert guard_site_access(client, "https://x/") is True
    with pytest.raises(SourceError) as info:
        guard_site_access(client, "https://x/")
    assert info.value.detail == ANON_WALL_DETAIL
    client.end_probe()
    assert guard_site_access(client, "https://x/") is True
