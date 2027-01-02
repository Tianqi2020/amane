"""角落小窗过盾 (``net.corner_window``): 全部用假启动器 / 假直连 / 假时钟, 不开浏览器、不连网、不碰桌面."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.config.manager import CornerWindowConfig, HotSettings
from amane.enums import BrowserBackendName, CornerAnchor, ForumWindowMode
from amane.forum import launcher as forum_launcher
from amane.forum.errors import StopReason
from amane.forum.offscreen import (
    SW_SHOWNOACTIVATE,
    SWP_NOACTIVATE,
    CornerSpec,
    Guard,
    WindowGate,
    WindowInfo,
    corner_position,
)
from amane.net import corner_window as cw
from amane.net.browser import BrowserPool
from amane.net.challenge import pause_bypass
from amane.net.corner_window import (
    CornerCode,
    CornerWindowBackend,
    CornerWindowSettings,
    corner_code_of,
)
from amane.net.errors import (
    BROWSER_PAUSED_DETAIL,
    SELECTOR_TIMEOUT,
    FailureKind,
    FailureReason,
    RequestError,
    RequestFailure,
)
from amane.net.login_window import LoginWindowManager, claim_profile, login_window_running, release_profile

URL = "https://www.javlibrary.com/cn/vl_searchbyid.php?keyword=ABC-123"
OK_HTML = "<html><body><div id='video_id'>ABC-123</div></body></html>"
CHALLENGE_HTML = (
    "<html><head><title>Just a moment...</title></head><body><script>window._cf_chl_opt = {};</script></body></html>"
)
UA = "Mozilla/5.0 (Windows NT 10.0; rv:150.0) Gecko/20100101 Firefox/150.0"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Page:
    def __init__(self, pages: list[str], user_agent: str) -> None:
        self._pages = list(pages)
        self._ua = user_agent
        self.goto_calls: list[str] = []

    async def goto(self, url: str, *, timeout: float, wait_until: str) -> None:
        self.goto_calls.append(url)

    async def content(self) -> str:
        return self._pages.pop(0) if len(self._pages) > 1 else self._pages[0]

    async def evaluate(self, script: str) -> str:
        assert script == "navigator.userAgent"
        return self._ua


class _Context:
    def __init__(self, page: _Page, cookies: list[dict[str, Any]]) -> None:
        self.pages = [page]
        self._cookies = cookies
        self.added: list[Any] = []

    async def add_cookies(self, cookies: list[Any]) -> None:
        self.added.extend(cookies)

    async def cookies(self) -> list[dict[str, Any]]:
        return self._cookies

    async def new_page(self) -> _Page:  # pragma: no cover - 假 context 自带一页
        raise AssertionError("should reuse the first page")


class _Launcher:
    """记录每次开窗的参数; ``pages`` 是页面依次读到的正文 (最后一个一直重复)."""

    def __init__(
        self,
        pages: list[str] | None = None,
        *,
        cookies: list[dict[str, Any]] | None = None,
        user_agent: str = UA,
        error: Exception | None = None,
    ) -> None:
        self.pages = pages if pages is not None else [OK_HTML]
        self.cookies = (
            cookies
            if cookies is not None
            else [
                {"name": "cf_clearance", "value": "CF1", "domain": ".javlibrary.com"},
                {"name": "userid", "value": "U1", "domain": "www.javlibrary.com"},
                {"name": "other", "value": "X", "domain": ".example.com"},
            ]
        )
        self.user_agent = user_agent
        self.error = error
        self.calls: list[tuple[Path, str | None, CornerSpec]] = []
        self.page: _Page | None = None
        self.closed = 0

    def __call__(self, profile_dir: Path, proxy: str | None, corner: CornerSpec) -> Any:
        self.calls.append((profile_dir, proxy, corner))

        @contextlib.asynccontextmanager
        async def session() -> AsyncGenerator[_Context]:
            if self.error is not None:
                raise self.error
            self.page = _Page(self.pages, self.user_agent)
            try:
                yield _Context(self.page, self.cookies)
            finally:
                self.closed += 1

        return session()


class _Fetcher:
    def __init__(self, *results: tuple[int, str]) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, str, dict[str, str], str, str | None, float]] = []

    async def __call__(
        self, url: str, ua: str, cookies: Mapping[str, str], impersonate: str, proxy: str | None, timeout_s: float
    ) -> tuple[int, str, str | None]:
        self.calls.append((url, ua, dict(cookies), impersonate, proxy, timeout_s))
        status, text = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        return status, text, None


def _backend(
    launcher: _Launcher,
    fetcher: _Fetcher | None = None,
    *,
    clock: _Clock | None = None,
    settings: CornerWindowSettings | None = None,
    **kwargs: Any,
) -> CornerWindowBackend:
    clock = clock or _Clock()
    return CornerWindowBackend(
        settings=settings or CornerWindowSettings(confirm=False, timeout_s=30.0),
        profile_dir_for=lambda site: Path("profiles") / site,
        launcher=launcher,
        fetcher=fetcher or _Fetcher((200, OK_HTML)),
        available=kwargs.pop("available", lambda: True),
        blocker=kwargs.pop("blocker", lambda _idle: None),
        profile_busy=kwargs.pop("profile_busy", lambda _site: False),
        monotonic=clock,
        sleep=clock.sleep,
        **kwargs,
    )


async def _fetch(backend: CornerWindowBackend, *, proxy: str | None = None, cookies: Mapping[str, str] | None = None):
    return await backend.fetch(URL, scope="javlibrary", cookies=cookies, timeout_ms=30_000, proxy=proxy)


# --- 凭证复用: 同一会话里不要每次都开窗 ---


@pytest.mark.asyncio
async def test_first_fetch_opens_one_window_then_credential_is_reused() -> None:
    launcher = _Launcher()
    fetcher = _Fetcher((200, OK_HTML))
    backend = _backend(launcher, fetcher)
    assert await _fetch(backend) == (OK_HTML, None)
    assert backend.opened == 1
    assert launcher.closed == 1  # 过了验证就关窗
    assert backend.has_clearance("javlibrary")

    for _ in range(3):
        assert await _fetch(backend, cookies={"session": "S1", "cf_clearance": "STALE"}) == (OK_HTML, None)
    assert backend.opened == 1  # 之后的页面都不再开窗
    assert len(fetcher.calls) == 3
    _url, ua, cookies, impersonate, _proxy, _timeout = fetcher.calls[0]
    assert ua == UA
    assert impersonate == "firefox"  # 与 camoufox 同族的 TLS 指纹
    # 浏览器里的 cookie 优先 (cf_clearance 绑定它的 UA 与出口), 别站 cookie 不带, 调用方的补充 cookie 带上
    assert cookies == {"cf_clearance": "CF1", "userid": "U1", "session": "S1"}


@pytest.mark.asyncio
async def test_window_gets_corner_profile_proxy_and_cookies() -> None:
    corner = CornerSpec(400, 320, CornerAnchor.TOP_LEFT)
    launcher = _Launcher()
    backend = _backend(
        launcher, settings=CornerWindowSettings(confirm=False, corner=corner, timeout_s=30.0), proxy="http://global:1"
    )
    await _fetch(backend, cookies={"session": "S1"})
    assert launcher.calls == [(Path("profiles/javlibrary"), "http://global:1", corner)]
    assert launcher.page is not None
    assert launcher.page.goto_calls == [URL]


@pytest.mark.asyncio
async def test_site_proxy_overrides_global_for_window_and_reuse() -> None:
    launcher = _Launcher()
    fetcher = _Fetcher((200, OK_HTML))
    backend = _backend(launcher, fetcher, proxy="http://global:1")
    await _fetch(backend, proxy="http://site:2")
    await _fetch(backend, proxy="http://site:2")
    assert launcher.calls[0][1] == "http://site:2"
    assert fetcher.calls[0][4] == "http://site:2"


@pytest.mark.asyncio
async def test_no_cf_clearance_means_no_credential() -> None:
    launcher = _Launcher(cookies=[{"name": "userid", "value": "U1", "domain": "www.javlibrary.com"}])
    backend = _backend(launcher)
    assert await _fetch(backend) == (OK_HTML, None)
    assert not backend.has_clearance("javlibrary")


@pytest.mark.asyncio
async def test_challenge_page_is_waited_out_then_passes() -> None:
    launcher = _Launcher([CHALLENGE_HTML, CHALLENGE_HTML, OK_HTML])
    backend = _backend(launcher)
    assert await _fetch(backend) == (OK_HTML, None)


@pytest.mark.asyncio
async def test_window_stays_open_a_few_seconds_after_passing() -> None:
    """过了验证后再等 CLOSE_DELAY_S 才关窗 (时钟是假的: 看睡了多久)."""
    from amane.net.corner_window import CLOSE_DELAY_S, POLL_INTERVAL_S

    clock = _Clock()
    backend = _backend(_Launcher([CHALLENGE_HTML, OK_HTML]), clock=clock)
    t0 = clock.now
    assert await _fetch(backend) == (OK_HTML, None)
    assert clock.now - t0 == pytest.approx(POLL_INTERVAL_S + CLOSE_DELAY_S)


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_window() -> None:
    import asyncio

    launcher = _Launcher()
    backend = _backend(launcher, _Fetcher((200, OK_HTML)))
    results = await asyncio.gather(*(_fetch(backend) for _ in range(4)))
    assert all(r == (OK_HTML, None) for r in results)
    assert backend.opened == 1


# --- 超时、失败、冷却: 不能无限重试 ---


@pytest.mark.asyncio
async def test_timeout_returns_coded_failure_and_enters_cooldown() -> None:
    clock = _Clock()
    launcher = _Launcher([CHALLENGE_HTML])
    backend = _backend(launcher, clock=clock)
    result = await _fetch(backend)
    assert result is not None
    html, failure = result
    assert html is None
    assert failure is not None
    assert corner_code_of(failure) is CornerCode.TIMEOUT
    assert failure.message.startswith("corner_timeout:")
    assert failure.kind is FailureKind.TIMEOUT
    assert failure.reason is FailureReason.CLOUDFLARE_CHALLENGE
    assert launcher.closed == 1  # 超时也关窗
    assert backend.opened == 1

    # 冷却期内不再开窗, 立刻返回 corner_cooldown
    result = await _fetch(backend)
    assert result is not None
    assert corner_code_of(result[1]) is CornerCode.COOLDOWN
    assert backend.opened == 1
    # 冷却过后才再开一次
    clock.now += cw.FAILURE_COOLDOWN_S + 1
    await _fetch(backend)
    assert backend.opened == 2


@pytest.mark.asyncio
async def test_launch_failure_is_coded_and_logged() -> None:
    from structlog.testing import capture_logs

    backend = _backend(_Launcher(error=RuntimeError("secret path C:\\x")))
    with capture_logs() as logs:
        result = await _fetch(backend)
    assert result is not None and result[1] is not None
    assert corner_code_of(result[1]) is CornerCode.LAUNCH_FAILED
    assert "secret" not in result[1].message  # 只给异常类名
    warnings = [e for e in logs if e["event"] == "corner window failed"]
    assert warnings and warnings[0]["code"] == "corner_launch_failed"
    assert warnings[0]["log_level"] == "warning"


@pytest.mark.asyncio
async def test_rejected_credential_reopens_window_once_after_min_interval() -> None:
    clock = _Clock()
    launcher = _Launcher()
    fetcher = _Fetcher((200, OK_HTML), (403, CHALLENGE_HTML))
    backend = _backend(launcher, fetcher, clock=clock)
    await _fetch(backend)  # 开窗拿到凭证
    clock.now += cw.REOPEN_MIN_S + 1
    fetcher.results = [(403, CHALLENGE_HTML)]
    assert await _fetch(backend) == (OK_HTML, None)  # 凭证被拒 -> 作废 -> 重新开窗
    assert backend.opened == 2

    # 凭证刚拿到就又被拒 (出口 / 指纹对不上): 不再反复开窗
    result = await _fetch(backend)
    assert result is not None
    assert corner_code_of(result[1]) is CornerCode.COOLDOWN
    assert backend.opened == 2


@pytest.mark.asyncio
async def test_rate_limit_and_404_keep_the_credential() -> None:
    launcher = _Launcher()
    fetcher = _Fetcher((200, OK_HTML))
    backend = _backend(launcher, fetcher)
    await _fetch(backend)
    fetcher.results = [(429, "slow down")]
    result = await _fetch(backend)
    assert result is not None and result[1] is not None
    assert result[1].reason is FailureReason.RATE_LIMITED
    fetcher.results = [(404, "nope")]
    result = await _fetch(backend)
    assert result is not None and result[1] is not None and result[1].status == 404
    assert backend.has_clearance("javlibrary")
    assert backend.opened == 1


# --- 推迟 / 不适用 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocker_result", "code"),
    [
        (StopReason.USER_ACTIVE, CornerCode.DEFERRED_USER_ACTIVE),
        (StopReason.SCREEN_LOCKED, CornerCode.DEFERRED_LOCKED),
    ],
)
async def test_user_activity_or_lock_defers_without_opening(blocker_result: StopReason, code: CornerCode) -> None:
    from structlog.testing import capture_logs

    launcher = _Launcher()
    backend = _backend(launcher, blocker=lambda _idle: blocker_result)
    with capture_logs() as logs:
        result = await _fetch(backend)
    assert result is not None and result[1] is not None
    assert result[1].message == BROWSER_PAUSED_DETAIL  # 下游认作「没发请求」
    assert launcher.calls == []
    assert any(e.get("code") == str(code) for e in logs)


@pytest.mark.asyncio
async def test_blocker_receives_idle_minutes_setting() -> None:
    seen: list[int] = []
    backend = _backend(
        _Launcher(),
        settings=CornerWindowSettings(confirm=False, idle_minutes=15, timeout_s=30.0),
        blocker=lambda idle: seen.append(idle),
    )
    await _fetch(backend)
    assert seen == [15]


@pytest.mark.asyncio
async def test_login_window_open_defers() -> None:
    launcher = _Launcher()
    backend = _backend(launcher, profile_busy=lambda site: site == "javlibrary")
    result = await _fetch(backend)
    assert result is not None and result[1] is not None
    assert result[1].message == BROWSER_PAUSED_DETAIL
    assert launcher.calls == []


@pytest.mark.asyncio
async def test_unavailable_machine_falls_back_to_backend_chain() -> None:
    launcher = _Launcher()
    backend = _backend(launcher, available=lambda: False)
    assert await _fetch(backend) is None
    assert launcher.calls == []


@pytest.mark.asyncio
async def test_other_sites_and_disabled_are_not_handled() -> None:
    assert not _backend(_Launcher()).handles("javdb")
    assert _backend(_Launcher()).handles("javlibrary")
    off = _backend(_Launcher(), settings=CornerWindowSettings(confirm=False, enabled=False))
    assert not off.handles("javlibrary")
    assert await off.fetch(URL, scope="javlibrary", timeout_ms=1000) is None


def test_profile_claim_blocks_login_window_and_login_window_blocks_claim() -> None:
    manager = LoginWindowManager(display_check=lambda: True)
    assert claim_profile("javlibrary")
    try:
        assert not claim_profile("javlibrary")
        status = manager.start(
            "javlibrary",
            login_url="https://www.javlibrary.com/cn/login.php",
            form=None,  # type: ignore[arg-type]
            probe=None,  # type: ignore[arg-type]
            username="u",
            password="p",
            hosts=("www.javlibrary.com",),
            profile_dir=Path("profiles/javlibrary"),
            proxy=None,
            on_success=None,  # type: ignore[arg-type]
        )
        assert status.reason == "profile_busy"
        assert not login_window_running("javlibrary")
    finally:
        release_profile("javlibrary")
    assert claim_profile("javlibrary")
    release_profile("javlibrary")


# --- 接进 BrowserPool: 先用凭证 -> solver -> 小窗兜底, 失败暂停 (Q229) 与后端链 ---

CHAIN_HTML = "<html>chain</html>"


class _ChainBackend:
    """假后端; ``results`` 依次返回 (最后一个一直重复)."""

    def __init__(self, *results: tuple[str | None, RequestFailure | None]) -> None:
        self.results = list(results) or [(CHAIN_HTML, None)]
        self.calls = 0

    async def get_page(self, url: str, **kwargs: Any) -> tuple[str | None, RequestFailure | None]:
        self.calls += 1
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    async def close(self) -> None:
        pass


SOLVER_BLOCKED = (CHALLENGE_HTML, None)
SELECTOR_TIMEOUT_FAILURE = RequestFailure(kind=FailureKind.TIMEOUT, message=f"{SELECTOR_TIMEOUT}: #video_id")
"""solver 拿回的还是挑战页 (solver 过不了时的样子)."""
SOLVER_DOWN: tuple[None, RequestFailure] = (
    None,
    RequestFailure(kind=FailureKind.CURL, message="connect refused", solver_unreachable=True),
)
"""远端过盾服务连不上: 唯一转本机小窗的情况 (R-57)."""


def _pool(
    corner: CornerWindowBackend,
    *,
    threshold: int = 2,
    solver: _ChainBackend | None = None,
    solver_url: str = "http://solver.test:8191",
    extra: _ChainBackend | None = None,
    extra_first: bool = False,
) -> tuple[BrowserPool, _ChainBackend]:
    class _Web:
        async def acquire(self, url: str) -> None:
            pass

    backends = [BrowserBackendName.SOLVER] + ([BrowserBackendName.PATCHRIGHT] if extra is not None else [])
    if extra_first:
        backends.reverse()
    pool = BrowserPool(
        default_backends=backends,
        solver_url=solver_url,
        proxy=None,
        web_client=_Web(),  # type: ignore[arg-type]
        timeout_ms=30_000,
        failure_pause_threshold=threshold,
        failure_pause_s=600.0,
        corner=corner,
    )
    chain = solver or _ChainBackend()
    pool._instances[BrowserBackendName.SOLVER] = chain  # type: ignore[assignment]
    if extra is not None:
        pool._instances[BrowserBackendName.PATCHRIGHT] = extra  # type: ignore[assignment]
    return pool, chain


@pytest.mark.asyncio
async def test_pool_tries_solver_before_opening_corner_window() -> None:
    launcher = _Launcher()
    pool, solver = _pool(_backend(launcher))
    assert await pool.get_page(URL, scope="javlibrary") == (CHAIN_HTML, None)
    assert solver.calls == 1
    assert launcher.calls == []  # solver 过了就不开窗
    # 别的来源照走后端链
    assert await pool.get_page("https://other.test/", scope="other") == (CHAIN_HTML, None)
    assert solver.calls == 2


@pytest.mark.asyncio
async def test_pool_solver_only_never_enters_corner_window() -> None:
    launcher = _Launcher()
    extra = _ChainBackend(("<html>patchright</html>", None))
    corner = _backend(launcher)
    assert await _fetch(corner) == (OK_HTML, None)  # 手里已有凭证: solver_only 也不用它
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_BLOCKED), extra=extra, extra_first=True)
    opened = len(launcher.calls)

    assert await pool.get_page(URL, scope="javlibrary", solver_only=True) == SOLVER_BLOCKED
    assert (solver.calls, extra.calls, len(launcher.calls)) == (1, 0, opened)


@pytest.mark.asyncio
async def test_listed_solver_only_source_never_opens_a_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """保存过的设置里仍列着只走过盾服务的来源: 不归小窗管, 后台取页与「打开验证窗口」都不开窗."""
    monkeypatch.setattr(cw, "solver_only_sources", lambda: frozenset({"gated"}))  # 模块顶部按名导入, 要换这边的
    settings = CornerWindowSettings.from_config(CornerWindowConfig(sites=["gated"], confirm=False))
    launcher = _Launcher()
    corner = _backend(launcher, settings=settings)
    pool, _solver = _pool(corner, solver=_ChainBackend(SOLVER_DOWN))

    assert not corner.handles("gated")
    assert await pool.open_corner_window("gated", URL) is None
    await pool.get_page(URL, scope="gated")
    assert launcher.calls == []


def test_real_solver_only_source_listed_in_sites_is_dropped() -> None:
    """不打桩: avwikidb 的爬虫声明了 ``solver_only``, 列进 ``sites`` 也不归小窗管."""
    config = CornerWindowConfig(sites=["avwikidb", "javlibrary"])
    assert CornerWindowSettings.from_config(config).sites == {"javlibrary"}


@pytest.mark.asyncio
async def test_xslist_asks_before_opening_a_window() -> None:
    """R-57 第 3 条: xslist 要开窗时先记「等你确认」出横幅, 没点不开; 点了才开."""
    url = "https://xslist.org/en/model/1.html"
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    defaults = CornerWindowSettings.from_config(CornerWindowConfig())
    corner = _backend(launcher, settings=defaults, on_pending=lambda site, pending: events.append((site, pending)))
    pool, _ = _pool(corner, solver=_ChainBackend(SOLVER_DOWN))

    html, failure = await pool.get_page(url, scope="xslist")

    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert launcher.calls == [] and events == [("xslist", True)]
    assert await pool.open_corner_window("xslist", "https://xslist.org/") == (OK_HTML, None)
    assert len(launcher.calls) == 1 and events[-1] == ("xslist", False)


@pytest.mark.asyncio
async def test_pool_opens_corner_window_only_when_solver_is_unreachable() -> None:
    launcher = _Launcher()
    corner = _backend(launcher)
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_DOWN))
    assert await pool.get_page(URL, scope="javlibrary") == (OK_HTML, None)
    assert solver.calls == 1
    assert len(launcher.calls) == 1
    assert pool.has_clearance("javlibrary")
    # 小窗拿到凭证后直连取页: 不再问 solver, 也不再开窗
    assert await pool.get_page(URL, scope="javlibrary") == (OK_HTML, None)
    assert solver.calls == 1 and len(launcher.calls) == 1


@pytest.mark.asyncio
async def test_pool_tries_solver_again_after_it_failed() -> None:
    """R-57: 没有「失败后一段时间直接开本机」的捷径, 凭证作废后每次都先试远端."""
    clock = _Clock()
    launcher = _Launcher()
    corner = _backend(launcher, _Fetcher((403, CHALLENGE_HTML)), clock=clock)
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_DOWN))
    assert await pool.get_page(URL, scope="javlibrary") == (OK_HTML, None)
    clock.now += cw.REOPEN_MIN_S + 1
    solver.results = [(CHAIN_HTML, None)]  # 远端好了
    assert await pool.get_page(URL, scope="javlibrary") == (CHAIN_HTML, None)
    assert solver.calls == 2 and len(launcher.calls) == 1


@pytest.mark.asyncio
async def test_pool_without_solver_address_opens_corner_window_directly() -> None:
    launcher = _Launcher()
    pool, solver = _pool(_backend(launcher), solver_url="")
    assert await pool.get_page(URL, scope="javlibrary") == (OK_HTML, None)
    assert solver.calls == 0 and len(launcher.calls) == 1


@pytest.mark.asyncio
async def test_pool_returns_solver_selector_timeout_without_opening_window() -> None:
    launcher = _Launcher()
    timeout = SELECTOR_TIMEOUT_FAILURE
    pool, _solver = _pool(_backend(launcher), solver=_ChainBackend(("<html>page</html>", timeout)))
    html, failure = await pool.get_page(URL, scope="javlibrary")
    assert html == "<html>page</html>" and failure is timeout
    assert launcher.calls == []


@pytest.mark.asyncio
async def test_pool_falls_back_to_chain_when_corner_unavailable() -> None:
    pool, chain = _pool(_backend(_Launcher(), available=lambda: False))
    assert await pool.get_page(URL, scope="javlibrary") == (CHAIN_HTML, None)
    assert chain.calls == 1


@pytest.mark.asyncio
async def test_pool_keeps_chain_order_when_corner_unavailable() -> None:
    # 本机开不了窗 (非 Windows / 没装 camoufox): 不先试 solver, 照用户设的后端顺序
    extra = _ChainBackend(("<html>patchright</html>", None))
    corner = _backend(_Launcher(), available=lambda: False)
    pool, solver = _pool(corner, extra=extra, extra_first=True)
    assert await pool.get_page(URL, scope="javlibrary") == ("<html>patchright</html>", None)
    assert solver.calls == 0 and extra.calls == 1


def _available_once() -> Any:
    """第一次问「开得了窗吗」答是, 之后答否 (开窗前一刻发现开不了)."""
    answers = iter([True])
    return lambda: next(answers, False)


@pytest.mark.asyncio
async def test_pool_does_not_retry_solver_in_chain_when_window_cannot_open() -> None:
    extra = _ChainBackend(("<html>patchright</html>", None))
    corner = _backend(_Launcher(), available=_available_once())
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_DOWN), extra=extra)
    assert await pool.get_page(URL, scope="javlibrary") == ("<html>patchright</html>", None)
    assert solver.calls == 1  # 开窗前已试过 solver, 后端链里不再试第二次
    assert extra.calls == 1


@pytest.mark.asyncio
async def test_pool_returns_solver_page_when_window_cannot_open_and_chain_is_only_solver() -> None:
    corner = _backend(_Launcher(), available=_available_once())
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_BLOCKED))
    assert await pool.get_page(URL, scope="javlibrary") == SOLVER_BLOCKED  # 交还质询页正文, 由上层归类
    assert solver.calls == 1
    failure = RequestFailure(kind=FailureKind.CURL, message="solver down", reason=FailureReason.NETWORK)
    corner2 = _backend(_Launcher(), available=_available_once())
    pool2, _solver2 = _pool(corner2, solver=_ChainBackend((None, failure)))
    assert await pool2.get_page(URL, scope="javlibrary") == (None, failure)


class _SlowSolver(_ChainBackend):
    """每次取页要一点时间 (真实 solver 要几十秒): 用来测并发请求排队."""

    async def get_page(self, url: str, **kwargs: Any) -> tuple[str | None, RequestFailure | None]:
        await asyncio.sleep(0.02)
        return await super().get_page(url, **kwargs)


@pytest.mark.asyncio
async def test_pool_concurrent_requests_try_solver_once() -> None:
    launcher = _Launcher()
    pool, solver = _pool(_backend(launcher), solver=_SlowSolver(SOLVER_DOWN))
    results = await asyncio.gather(*(pool.get_page(URL, scope="javlibrary") for _ in range(4)))
    assert results == [(OK_HTML, None)] * 4
    assert solver.calls == 1  # 排队的请求轮到时看到小窗凭证, 不再去试 solver
    assert len(launcher.calls) == 1


class _RaisingSolver(_ChainBackend):
    async def get_page(self, url: str, **kwargs: Any) -> tuple[str | None, RequestFailure | None]:
        self.calls += 1
        raise RuntimeError("solver exploded")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "solver",
    [
        _ChainBackend(SOLVER_BLOCKED),
        _ChainBackend(
            (
                None,
                RequestFailure(kind=FailureKind.UNEXPECTED, message="x", reason=FailureReason.CLOUDFLARE_CHALLENGE),
            )
        ),
        _ChainBackend((None, RequestFailure(kind=FailureKind.TIMEOUT, message="Maximum timeout reached"))),
        _ChainBackend((None, RequestFailure(kind=FailureKind.UNEXPECTED, message="net::ERR_CONNECTION_REFUSED"))),
        _RaisingSolver(),
    ],
    ids=["页面仍是质询", "回报没过盾", "回报过盾超时", "目标站连不上", "后端抛错"],
)
async def test_pool_stays_queued_when_solver_is_reachable(solver: _ChainBackend) -> None:
    """R-57: 远端服务连得上就不转本机: 不开窗、不出横幅、不换本机引擎, 按失败交回排队."""
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    extra = _ChainBackend(("<html>patchright</html>", None))
    pool, _ = _pool(_asking(launcher, events), solver=solver, extra=extra)
    html, failure = await pool.get_page(URL, scope="javlibrary")
    assert failure is not None or html == CHALLENGE_HTML
    assert (launcher.calls, events, extra.calls, solver.calls) == ([], [], 0, 1)
    await pool.get_page(URL, scope="javlibrary")
    assert solver.calls == 2  # 下一次照样先试远端


@pytest.mark.asyncio
async def test_pool_pauses_source_after_repeated_corner_failures() -> None:
    clock = _Clock()
    launcher = _Launcher([CHALLENGE_HTML])
    pool, chain = _pool(_backend(launcher, clock=clock), threshold=2, solver=_ChainBackend(SOLVER_DOWN))
    first = await pool.get_page(URL, scope="javlibrary")
    assert corner_code_of(first[1]) is CornerCode.TIMEOUT
    clock.now += cw.FAILURE_COOLDOWN_S + 1
    await pool.get_page(URL, scope="javlibrary")  # 第二次失败 -> 达到阈值, 暂停
    assert pool.paused("javlibrary")
    opened = launcher.calls[:]
    html, failure = await pool.get_page(URL, scope="javlibrary")
    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert launcher.calls == opened  # 暂停期间不开窗
    assert chain.calls == 2  # 每次都先试 solver (R-57 不跳过); 暂停以后连 solver 也不试


@pytest.mark.asyncio
async def test_pool_does_not_count_deferrals_toward_pause() -> None:
    pool, _chain = _pool(
        _backend(_Launcher(), blocker=lambda _idle: StopReason.USER_ACTIVE),
        threshold=2,
        solver=_ChainBackend(SOLVER_DOWN),
    )
    for _ in range(5):
        html, failure = await pool.get_page(URL, scope="javlibrary")
        assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert not pool.paused("javlibrary")


@pytest.mark.asyncio
async def test_fetch_without_window_only_reuses_credential() -> None:
    launcher = _Launcher()
    backend = _backend(launcher)
    assert await backend.fetch(URL, scope="javlibrary", timeout_ms=30_000, allow_window=False) is None
    assert launcher.calls == []  # 没凭证也不开窗
    await _fetch(backend)  # 开窗拿凭证
    assert await backend.fetch(URL, scope="javlibrary", timeout_ms=30_000, allow_window=False) == (OK_HTML, None)
    assert len(launcher.calls) == 1


# --- 设置 -> 行为 ---


def test_settings_from_config_maps_every_field() -> None:
    config = CornerWindowConfig(
        enabled=False,
        sites=[" JavLibrary ", "javdb", "javdb", "xslist"],  # 重复与大小写归一
        anchor=CornerAnchor.TOP_LEFT,
        width=500,
        height=400,
        timeout_seconds=45,
        idle_minutes=7,
        confirm=False,
    )
    settings = CornerWindowSettings.from_config(config)
    assert settings == CornerWindowSettings(
        enabled=False,
        sites=frozenset({"javlibrary", "javdb", "xslist"}),
        corner=CornerSpec(500, 400, CornerAnchor.TOP_LEFT),
        timeout_s=45.0,
        idle_minutes=7,
        confirm=False,
    )
    defaults = CornerWindowSettings.from_config(CornerWindowConfig())
    assert defaults.enabled and defaults.sites == frozenset({"javlibrary", "javten", "xslist"})
    assert defaults.confirm  # 默认开窗前先问


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_s", [20.0, 90.0])
async def test_timeout_setting_bounds_the_window_wait(timeout_s: float) -> None:
    clock = _Clock()
    backend = _backend(
        _Launcher([CHALLENGE_HTML]), clock=clock, settings=CornerWindowSettings(confirm=False, timeout_s=timeout_s)
    )
    start = clock.now
    await _fetch(backend)
    waited = clock.now - start
    assert timeout_s <= waited < timeout_s + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_enabled_setting_switches_corner_on_and_off(enabled: bool) -> None:
    backend = _backend(_Launcher(), settings=CornerWindowSettings(confirm=False, enabled=enabled))
    result = await _fetch(backend)
    assert (result is not None) is enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("sites", [frozenset({"javlibrary"}), frozenset({"javdb"})])
async def test_sites_setting_selects_sources(sites: frozenset[str]) -> None:
    backend = _backend(_Launcher(), settings=CornerWindowSettings(confirm=False, sites=sites))
    assert backend.handles("javlibrary") is ("javlibrary" in sites)


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        (CornerAnchor.BOTTOM_RIGHT, (1240, 560)),
        (CornerAnchor.BOTTOM_LEFT, (0, 560)),
        (CornerAnchor.TOP_RIGHT, (1240, 0)),
        (CornerAnchor.TOP_LEFT, (0, 0)),
    ],
)
def test_anchor_and_size_decide_the_window_position(anchor: CornerAnchor, expected: tuple[int, int]) -> None:
    area = (0, 0, 1920, 1040)
    assert corner_position(area, 680, 480, anchor) == expected
    assert corner_position(area, 400, 300, CornerAnchor.BOTTOM_RIGHT) == (1520, 740)


def test_startup_window_uses_corner_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forum_launcher, "primary_work_area", lambda: (0, 0, 1920, 1040))
    spec = CornerSpec(400, 300, CornerAnchor.TOP_RIGHT)
    assert forum_launcher.startup_window(ForumWindowMode.OFFSCREEN, "win32", spec) == ((1520, 0), (400, 300))
    # 默认 (论坛): 右下角 680x520
    assert forum_launcher.startup_window(ForumWindowMode.OFFSCREEN, "win32") == ((1240, 520), (680, 520))


def test_default_launcher_holds_gate_passes_corner_and_restores_window_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    seen: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def fake_launch(profile_dir: Path, options: Any, corner: CornerSpec) -> AsyncGenerator[str]:
        seen["options"], seen["corner"] = options, corner
        forum_launcher.write_window_position(profile_dir, position=(1240, 520), size=(680, 520))
        yield "context"

    monkeypatch.setattr(forum_launcher, "launch_camoufox", fake_launch)
    spec = CornerSpec(500, 400, CornerAnchor.BOTTOM_LEFT)

    async def run() -> None:
        async with cw.default_launcher(tmp_path, "http://p:1", spec) as context:
            assert context == "context"

    asyncio.run(run())
    options = seen["options"]
    assert options.window_mode is ForumWindowMode.OFFSCREEN  # 有窗口 + 守护 (角落, 不激活)
    assert isinstance(options.gate, WindowGate) and options.gate.held  # 一直保持在角落, 不挪屏外
    assert options.proxy == "http://p:1"
    assert seen["corner"] == spec
    # 关窗后登录窗口用的窗口位置恢复 (不会开成角落小窗)
    window = json.loads((tmp_path / "xulstore.json").read_text(encoding="utf-8"))[
        "chrome://browser/content/browser.xhtml"
    ]["main-window"]
    assert "screenX" not in window and window["width"] == "1280"


# --- 守护: 不激活地放到设置的角落 ---


class _FakeOps:
    def __init__(self, window: WindowInfo, area: tuple[int, int, int, int]) -> None:
        self.window = window
        self.area = area
        self.moves: list[int] = []

    def browser_pids(self, profile_dir: Path) -> set[int]:
        return {1}

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        return [self.window]

    def move_offscreen(self, handle: int) -> None:  # pragma: no cover
        raise AssertionError("held guard must not move the window offscreen")

    def window_info(self, handle: int) -> WindowInfo | None:
        return self.window

    def virtual_screen_bounds(self) -> tuple[int, int]:
        return 0, 1920

    def foreground_window(self) -> tuple[int, int]:
        return 0, 0

    def move_to_corner(self, handle: int) -> None:
        self.moves.append(handle)

    def work_area(self) -> tuple[int, int, int, int] | None:
        return self.area


def test_guard_keeps_window_at_configured_corner_and_never_offscreen() -> None:
    area = (0, 0, 1920, 1040)
    spec = CornerSpec(400, 300, CornerAnchor.TOP_LEFT)
    in_place = _FakeOps(WindowInfo(7, 0, 0, 400, 300), area)  # 已在左上角
    guard = Guard(in_place, Path("profile"), gate=WindowGate(held=True), corner=spec)  # type: ignore[arg-type]
    guard.sweep()
    assert in_place.moves == []
    # 窗口在右下角 (默认位置), 而设置要左上: 要挪
    misplaced = _FakeOps(WindowInfo(7, 1240, 520, 1920, 1040), area)
    guard = Guard(misplaced, Path("profile"), gate=WindowGate(held=True), corner=spec)  # type: ignore[arg-type]
    guard.sweep()
    assert misplaced.moves == [7]


@pytest.mark.skipif(sys.platform != "win32", reason="Win32WindowOps 只在 Windows 上构造")
def test_win32_ops_place_corner_window_without_activating(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.forum import offscreen

    calls: dict[str, Any] = {}

    class _User32:
        def SetWindowPos(self, handle: int, after: Any, x: int, y: int, w: int, h: int, flags: int) -> int:
            calls["pos"] = (x, y, w, h, flags)
            return 1

        def SetWindowPlacement(self, handle: int, placement: Any) -> int:
            calls["placement"] = placement._obj
            return 1

    spec = CornerSpec(500, 400, CornerAnchor.TOP_RIGHT)
    ops = offscreen.Win32WindowOps(spec)
    ops._user32 = _User32()
    monkeypatch.setattr(offscreen, "primary_work_area", lambda: (0, 0, 1920, 1040))

    monkeypatch.setattr(ops, "window_info", lambda handle: WindowInfo(5, 100, 100, 700, 600, maximized=False))
    ops.move_to_corner(5)
    x, y, w, h, flags = calls["pos"]
    assert (x, y, w, h) == (1320, 0, 600, 500)  # 普通窗口保持现有大小, 只挪到右上角
    assert flags & SWP_NOACTIVATE  # 不激活

    monkeypatch.setattr(ops, "window_info", lambda handle: WindowInfo(5, 0, 0, 1920, 1040, maximized=True))
    ops.move_to_corner(5)
    placement = calls["placement"]
    assert placement.showCmd == SW_SHOWNOACTIVATE  # 最大化的窗口一次还原并放好, 不激活
    rect = placement.rcNormalPosition
    assert (rect.left, rect.top, rect.right, rect.bottom) == (1420, 0, 1920, 400)


# --- 开窗前先问 (confirm) ---


def _asking(launcher: _Launcher, events: list[tuple[str, bool]], **kwargs: Any) -> CornerWindowBackend:
    return _backend(
        launcher,
        settings=CornerWindowSettings(timeout_s=30.0),  # confirm 默认开
        on_pending=lambda site, pending: events.append((site, pending)),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_confirm_defers_background_window_and_raises_banner_once() -> None:
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    backend = _asking(launcher, events)
    for _ in range(3):
        result = await _fetch(backend)
        assert result is not None
        html, failure = result
        assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL  # 推迟: 没发请求
    assert launcher.calls == []  # 不问就不开窗
    assert backend.pending_scopes() == ["javlibrary"]
    assert events == [("javlibrary", True)]  # 横幅只登记一次


@pytest.mark.asyncio
@pytest.mark.parametrize(("solver_passes", "asked"), [(True, []), (False, [("javlibrary", True)])])
async def test_default_order_is_remote_solver_then_ask_before_a_local_window(
    solver_passes: bool, asked: list[tuple[str, bool]]
) -> None:
    """默认设置下 javlibrary: 远端过盾服务先试; 过了就不问; 连不上才问要不要开本机小窗, 不等人点, 这次按推迟返回."""
    await _assert_solver_then_ask("javlibrary", URL, solver_passes, asked)


@pytest.mark.asyncio
@pytest.mark.parametrize(("solver_passes", "asked"), [(True, []), (False, [("javten", True)])])
async def test_javten_default_order_is_the_same_as_javlibrary(
    solver_passes: bool, asked: list[tuple[str, bool]]
) -> None:
    """javten 连接方式同 javlibrary (用户 12-27): 同样先远端过盾, 没过才问, 无人点时按推迟返回."""
    await _assert_solver_then_ask("javten", "https://javten.com/ja/jav/search?kw=ABC-123", solver_passes, asked)


@pytest.mark.asyncio
async def test_javten_asks_when_the_remote_solver_cannot_be_reached() -> None:
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    defaults = CornerWindowSettings.from_config(CornerWindowConfig())
    corner = _backend(launcher, settings=defaults, on_pending=lambda site, pending: events.append((site, pending)))
    solver = _ChainBackend(SOLVER_DOWN)
    pool, _ = _pool(corner, solver=solver)

    html, failure = await pool.get_page("https://javten.com/", scope="javten")

    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert launcher.calls == [] and events == [("javten", True)]


async def _assert_solver_then_ask(site: str, url: str, solver_passes: bool, asked: list[tuple[str, bool]]) -> None:
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    defaults = CornerWindowSettings.from_config(CornerWindowConfig())
    corner = _backend(launcher, settings=defaults, on_pending=lambda site, pending: events.append((site, pending)))
    solver = _ChainBackend() if solver_passes else _ChainBackend(SOLVER_DOWN)
    pool, _ = _pool(corner, solver=solver)

    html, failure = await pool.get_page(url, scope=site)

    assert solver.calls == 1 and launcher.calls == []
    assert [event for event in events if event[1]] == asked
    if solver_passes:
        assert (html, failure) == (CHAIN_HTML, None)
    else:
        assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL


@pytest.mark.asyncio
async def test_confirm_off_opens_window_without_asking() -> None:
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    backend = _backend(
        launcher,
        settings=CornerWindowSettings(timeout_s=30.0, confirm=False),
        on_pending=lambda site, pending: events.append((site, pending)),
    )
    assert await _fetch(backend) == (OK_HTML, None)
    assert len(launcher.calls) == 1 and backend.pending_scopes() == []
    assert ("javlibrary", True) not in events


@pytest.mark.asyncio
async def test_confirm_does_not_stop_checks_the_user_started() -> None:
    # 测试登录、连接测试 (pause_bypass) 本来就是用户点的: 照常开窗
    launcher = _Launcher()
    backend = _asking(launcher, [])
    token = pause_bypass.set(True)
    try:
        assert await _fetch(backend) == (OK_HTML, None)
    finally:
        pause_bypass.reset(token)
    assert len(launcher.calls) == 1


@pytest.mark.asyncio
async def test_open_on_request_opens_the_waiting_url_and_clears_banner() -> None:
    clock = _Clock()
    launcher = _Launcher()
    events: list[tuple[str, bool]] = []
    backend = _asking(launcher, events, clock=clock, blocker=lambda _idle: StopReason.USER_ACTIVE)
    await _fetch(backend)  # 后台要开窗 -> 等确认
    assert backend.pending_scopes() == ["javlibrary"]
    # 用户点按钮: 不看「在用电脑」, 开等确认时记下的网址
    assert await backend.open_on_request("javlibrary", "https://www.javlibrary.com/cn/") == (OK_HTML, None)
    assert launcher.page is not None and launcher.page.goto_calls == [URL]
    assert backend.pending_scopes() == [] and events[-1] == ("javlibrary", False)
    assert backend.has_clearance("javlibrary")
    # 凭证在手: 后台请求直连, 不再问
    assert await _fetch(backend) == (OK_HTML, None)
    assert len(launcher.calls) == 1


@pytest.mark.asyncio
async def test_open_on_request_ignores_cooldown_and_uses_home_page_without_pending() -> None:
    clock = _Clock()
    launcher = _Launcher([CHALLENGE_HTML])
    backend = _backend(launcher, clock=clock, settings=CornerWindowSettings(timeout_s=30.0, confirm=False))
    first = await _fetch(backend)  # 过不了 -> 进冷却
    assert first is not None and corner_code_of(first[1]) is CornerCode.TIMEOUT
    launcher.pages = [OK_HTML]
    home = "https://www.javlibrary.com/cn/"
    assert await backend.open_on_request("javlibrary", home) == (OK_HTML, None)  # 冷却里也开
    assert launcher.page is not None and launcher.page.goto_calls[-1] == home
    assert await backend.open_on_request("javdb", "https://javdb.com/") is None  # 不归小窗管


@pytest.mark.asyncio
async def test_open_on_request_failure_keeps_banner() -> None:
    launcher = _Launcher([CHALLENGE_HTML])
    events: list[tuple[str, bool]] = []
    backend = _asking(launcher, events)
    await _fetch(backend)
    result = await backend.open_on_request("javlibrary", URL)
    assert result is not None and corner_code_of(result[1]) is CornerCode.TIMEOUT
    assert backend.pending_scopes() == ["javlibrary"]  # 没过: 横幅留着, 可以再点


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [(CHAIN_HTML, None), SOLVER_BLOCKED], ids=["过了", "连得上但没过"])
async def test_reachable_solver_clears_banner(later: tuple[str, None]) -> None:
    events: list[tuple[str, bool]] = []
    corner = _asking(_Launcher(), events)
    pool, solver = _pool(corner, solver=_ChainBackend(SOLVER_DOWN))
    html, failure = await pool.get_page(URL, scope="javlibrary")
    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert corner.pending_scopes() == ["javlibrary"]
    assert not pool.paused("javlibrary")  # 等确认不算失败
    solver.results = [later]
    assert await pool.get_page(URL, scope="javlibrary") == later
    assert corner.pending_scopes() == [] and events[-1] == ("javlibrary", False)


@pytest.mark.asyncio
async def test_close_clears_banner_and_listener_errors_do_not_break_fetch() -> None:
    events: list[tuple[str, bool]] = []
    backend = _asking(_Launcher(), events)
    await _fetch(backend)
    await backend.close()
    assert events == [("javlibrary", True), ("javlibrary", False)]

    def broken(_site: str, _pending: bool) -> None:
        raise RuntimeError("board down")

    noisy = _backend(_Launcher(), settings=CornerWindowSettings(timeout_s=30.0), on_pending=broken)
    result = await _fetch(noisy)
    assert result is not None
    html, failure = result
    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL


@pytest.mark.asyncio
async def test_pool_open_corner_window_clears_failure_pause() -> None:
    clock = _Clock()
    launcher = _Launcher([CHALLENGE_HTML])
    corner = _backend(launcher, clock=clock)
    pool, _ = _pool(corner, threshold=1, solver=_ChainBackend(SOLVER_BLOCKED))
    await pool.get_page(URL, scope="javlibrary")  # 开窗没过 -> 暂停
    assert pool.paused("javlibrary")
    launcher.pages = [OK_HTML]
    assert await pool.open_corner_window("javlibrary", URL) == (OK_HTML, None)  # 用户点按钮: 冷却里也开
    assert not pool.paused("javlibrary")  # 过了: 解除暂停, 刮削马上继续
    assert await pool.open_corner_window("javdb", "https://javdb.com/") is None


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        (
            {"sites": ["javlibrary", "javten"], "sites_seen": ["javlibrary", "javten"]},
            ["javlibrary", "javten", "xslist"],
        ),
        ({"sites": ["javlibrary"]}, ["javlibrary", "javten", "xslist"]),  # 更早的默认名单
        ({"sites": ["javten", "javlibrary"], "sites_seen": ["javlibrary", "javten"]}, ["javten", "javlibrary"]),
        ({"sites": ["javlibrary", "javten", "javdb"]}, ["javlibrary", "javten", "javdb"]),
        ({"sites": ["javlibrary"], "sites_seen": ["javlibrary", "javten"]}, ["javlibrary"]),
        ({"sites": []}, []),
        (  # 加过一次后用户删掉的不加回
            {"sites": ["javlibrary", "javten"], "sites_seen": ["javlibrary", "javten", "xslist"]},
            ["javlibrary", "javten"],
        ),
    ],
    ids=["等于旧默认", "更早默认", "改过顺序", "改过内容", "删过javten", "清空", "删过xslist"],
)
def test_saved_sites_get_xslist_only_when_equal_to_old_default(saved: dict[str, Any], expected: list[str]) -> None:
    hot = HotSettings.load_lenient({"network": {"browser": {"corner_window": saved}}})
    assert hot.network.browser.corner_window.sites == expected


class _SolverChannel:
    """过盾服务那一跳的通道替身: 异常 = 这一跳本身失败; dict = 服务的应答信封; ``(状态码, 文本)`` = 网关页."""

    def __init__(self, reply: object) -> None:
        self.reply = reply
        self.calls = 0

    async def acquire(self, url: str) -> None:
        pass

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        cmd = kwargs["json"]["cmd"]
        if cmd == "request.get":
            self.calls += 1
        if isinstance(self.reply, RequestFailure):
            raise RequestError(url, self.reply)
        status, body = (
            (200, json.dumps(self.reply)) if isinstance(self.reply, dict) else cast("tuple[int, str]", self.reply)
        )
        if cmd != "request.get" and isinstance(self.reply, dict):
            status, body = 200, json.dumps({"status": "ok"})
        return SimpleNamespace(status_code=status, content=body.encode(), text=body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "goes_local"),
    [
        (RequestFailure(kind=FailureKind.CURL, message="connect refused"), True),
        (RequestFailure(kind=FailureKind.TIMEOUT, message="timeout"), True),
        ((502, "<html>Bad Gateway</html>"), True),
        ({"status": "error", "message": "Error: Maximum timeout reached"}, False),
        ({"status": "error", "message": "Error solving the challenge"}, False),
        ({"status": "error", "message": "net::ERR_CONNECTION_REFUSED at https://www.javlibrary.com/"}, False),
    ],
    ids=["连不上服务", "服务传输超时", "网关够不着服务", "服务回报过盾超时", "服务回报没过盾", "目标站连不上"],
)
async def test_only_an_unreachable_solver_service_goes_local(reply: object, goes_local: bool) -> None:
    """R-57 「远端连不上了之后本机才会去跳」: 远端指过盾服务. 用真实的 solver 后端分出三种情况."""
    events: list[tuple[str, bool]] = []
    launcher = _Launcher()
    web = _SolverChannel(reply)
    pool = BrowserPool(
        default_backends=[BrowserBackendName.SOLVER],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=web,  # type: ignore[arg-type]
        timeout_ms=1000,
        corner=_asking(launcher, events),
    )

    html, failure = await pool.get_page(URL, scope="javlibrary")

    assert html is None and failure is not None
    assert launcher.calls == []
    assert events == ([("javlibrary", True)] if goes_local else [])
    assert (failure.message == BROWSER_PAUSED_DETAIL) is goes_local
    await pool.close()
