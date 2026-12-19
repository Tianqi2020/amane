"""Cloudflare 质询路由: 已知被挡来源直接过盾, 质询记忆带过期与 cookie 签名, 后端不可用回落直连."""

from __future__ import annotations

import asyncio
import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import SiteConfig
from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.challenge import ChallengeMemory, cookie_signature
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure
from amane.net.http import RateLimiters, WebClient
from tests.helpers import stub_web_session

_URL = "https://www.javlibrary.com/cn/"
_FAR_FUTURE = 4_000_000_000.0
_CHALLENGE_BODY = b"<script>window._cf_chl_opt={cvId:'3'}</script>"


def _challenge_error() -> RequestError:
    return RequestError(
        _URL,
        RequestFailure(
            kind=FailureKind.HTTP_STATUS,
            status=403,
            message="HTTP 403",
            body=_CHALLENGE_BODY,
            reason=FailureReason.CLOUDFLARE_CHALLENGE,
        ),
    )


@pytest.fixture
def mock_web():
    return AsyncMock()


@pytest.fixture
def mock_browser():
    browser = AsyncMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.SOLVER,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.get_page.return_value = ("<html>rendered</html>", None)
    browser.paused = MagicMock(return_value=False)
    return browser


def _client(web: Any, browser: Any, memory: ChallengeMemory | None = None) -> HttpClient:
    return HttpClient(web=web, browser=browser, browser_required=memory)


# ---------- 已知被挡来源 (needs_browser) ----------


@pytest.mark.asyncio
async def test_known_challenge_source_goes_straight_to_browser(mock_web, mock_browser):
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)

    assert await view.get_html(_URL) == "<html>rendered</html>"
    mock_web.get_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_challenge_source_with_login_cookie_still_goes_to_browser(mock_web, mock_browser):
    """只有登录 cookie (没有 cf_clearance) 不能让直连放行, 仍直接过盾, cookie 随渲染请求带上."""
    view = _client(mock_web, mock_browser).for_source(
        "javlibrary", SiteConfig(cookie={"session": "s"}), needs_browser=True
    )

    await view.get_html(_URL)

    mock_web.get_text.assert_not_awaited()
    assert mock_browser.get_page.await_args.kwargs["cookies"] == {"session": "s"}


@pytest.mark.asyncio
async def test_known_challenge_source_with_valid_clearance_tries_direct_first(mock_web, mock_browser):
    cfg = SiteConfig(cookie={"cf_clearance": "x"}, cookie_expires={"cf_clearance": _FAR_FUTURE})
    view = _client(mock_web, mock_browser).for_source("javlibrary", cfg, needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html(_URL) == "<html>direct</html>"
    assert mock_web.get_text.await_args.kwargs["cookies"]() == {"cf_clearance": "x"}
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_challenge_source_with_expired_clearance_goes_to_browser(mock_web, mock_browser):
    cfg = SiteConfig(cookie={"cf_clearance": "x"}, cookie_expires={"cf_clearance": 1.0})
    view = _client(mock_web, mock_browser).for_source("javlibrary", cfg, needs_browser=True)

    await view.get_html(_URL)

    mock_web.get_text.assert_not_awaited()
    assert mock_browser.get_page.await_args.kwargs["cookies"] is None


@pytest.mark.asyncio
async def test_clearance_cookie_direct_hits_challenge_then_renders_with_cookie(mock_web, mock_browser):
    """有 cookie 直连遇质询 → 升级渲染, cookie 照常带给浏览器后端."""
    cfg = SiteConfig(cookie={"cf_clearance": "x"}, cookie_expires={"cf_clearance": _FAR_FUTURE})
    view = _client(mock_web, mock_browser).for_source("javlibrary", cfg, needs_browser=True)
    mock_web.get_text.side_effect = _challenge_error()

    assert await view.get_html(_URL) == "<html>rendered</html>"
    assert mock_browser.get_page.await_args.kwargs["cookies"] == {"cf_clearance": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_browser", [False, True])
async def test_always_mode_renders(mock_web, mock_browser, needs_browser):
    view = _client(mock_web, mock_browser).for_source(
        "javlibrary", SiteConfig(use_browser=BrowserMode.ALWAYS), needs_browser=needs_browser
    )

    assert await view.get_html(_URL) == "<html>rendered</html>"
    mock_web.get_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_browser", [False, True])
async def test_off_mode_stays_direct(mock_web, mock_browser, needs_browser):
    view = _client(mock_web, mock_browser).for_source(
        "javlibrary", SiteConfig(use_browser=BrowserMode.OFF), needs_browser=needs_browser
    )
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html(_URL) == "<html>direct</html>"
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_challenge_source_without_usable_backend_goes_direct(mock_web, mock_browser):
    mock_browser.has_usable_backend.return_value = False
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html(_URL) == "<html>direct</html>"


# ---------- 共享记忆: 不被预切换污染, 随 cookie 变化失效, 会过期 ----------


@pytest.mark.asyncio
async def test_preset_is_not_written_into_shared_memory(mock_web, mock_browser):
    """无 cookie 建栈 (预切换) 后, 同一池带有效 cf_clearance 重建: 第一次请求直连."""
    memory = ChallengeMemory()
    first = _client(mock_web, mock_browser, memory).for_source("javlibrary", SiteConfig(), needs_browser=True)
    await first.get_html(_URL)
    mock_web.get_text.assert_not_awaited()

    cfg = SiteConfig(cookie={"cf_clearance": "x"}, cookie_expires={"cf_clearance": _FAR_FUTURE})
    rebuilt = _client(mock_web, mock_browser, memory).for_source("javlibrary", cfg, needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await rebuilt.get_html(_URL) == "<html>direct</html>"
    mock_web.get_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_memory_survives_rebuild_but_not_cookie_change(mock_web, mock_browser):
    memory = ChallengeMemory()
    first = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig())
    mock_web.get_text.side_effect = _challenge_error()
    await first.get_html(_URL)  # 直连遇质询 → 升级并记入共享记忆
    assert mock_web.get_text.await_count == 1

    same = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig())
    await same.get_html(_URL)
    assert mock_web.get_text.await_count == 1  # 重建后不再直连试探

    changed = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig(cookie={"cf_clearance": "new"}))
    mock_web.get_text.side_effect = None
    mock_web.get_text.return_value = "<html>direct</html>"
    assert await changed.get_html(_URL) == "<html>direct</html>"  # cookie 变了: 重新直连


@pytest.mark.asyncio
async def test_memory_expires_and_direct_is_retried(mock_web, mock_browser):
    now = [0.0]
    memory = ChallengeMemory(ttl_s=100.0, clock=lambda: now[0])
    view = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig())
    mock_web.get_text.side_effect = _challenge_error()
    await view.get_html(_URL)
    await view.get_html(_URL)
    assert mock_web.get_text.await_count == 1

    now[0] = 101.0
    mock_web.get_text.side_effect = None
    mock_web.get_text.return_value = "<html>direct</html>"
    assert await view.get_html(_URL) == "<html>direct</html>"


def test_cookie_signature_changes_with_value_and_is_empty_without_cookies():
    assert cookie_signature(None) == cookie_signature({}) == ""
    assert cookie_signature({"a": "1"}) != cookie_signature({"a": "2"})
    assert cookie_signature({"a": "1", "b": "2"}) == cookie_signature({"b": "2", "a": "1"})


# ---------- 后端不可用回落直连 ----------


@pytest.mark.asyncio
async def test_remembered_source_falls_back_to_direct_when_backend_fails(mock_web, mock_browser):
    memory = ChallengeMemory()
    view = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig())
    mock_web.get_text.side_effect = _challenge_error()
    await view.get_html(_URL)
    mock_browser.get_page.return_value = (None, RequestFailure(kind=FailureKind.CURL, message="solver down"))
    mock_web.get_text.side_effect = None
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html(_URL) == "<html>direct</html>"
    assert mock_web.get_text.await_count == 2
    assert not memory.active("minnano")


@pytest.mark.asyncio
async def test_unsolved_challenge_from_backend_does_not_fall_back(mock_web, mock_browser):
    view = _client(mock_web, mock_browser).for_source("minnano", SiteConfig())
    mock_web.get_text.side_effect = _challenge_error()
    await view.get_html(_URL)
    mock_browser.get_page.return_value = (
        None,
        RequestFailure(kind=FailureKind.UNEXPECTED, message="unsolved", reason=FailureReason.CLOUDFLARE_CHALLENGE),
    )

    with pytest.raises(RequestError):
        await view.get_html(_URL)
    assert mock_web.get_text.await_count == 1


@pytest.mark.asyncio
async def test_known_challenge_source_backend_failure_is_reported_not_retried_direct(mock_web, mock_browser):
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)
    mock_browser.get_page.return_value = (None, RequestFailure(kind=FailureKind.CURL, message="solver down"))

    with pytest.raises(RequestError):
        await view.get_html(_URL)
    mock_web.get_text.assert_not_awaited()


# ---------- 从 WebClient 快速失败一路到 HttpClient 升级渲染 (不 mock 直连层) ----------


class _Resp:
    def __init__(self, status: int, content: bytes, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self.content = content
        self.headers = headers or {}
        self.quit_now = None

    async def aclose(self) -> None:
        return None


class _Session:
    def __init__(self, *responses: _Resp) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses)

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        self.calls.append({"url": url, **kwargs})
        return self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]


def _real_web(monkeypatch: pytest.MonkeyPatch, session: _Session) -> WebClient:
    monkeypatch.setattr(random, "choice", lambda options: options[0])

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    web = WebClient(limiters=RateLimiters(default_rate=100), challenge_rotations=0)
    stub_web_session(monkeypatch, web, session)
    return web


@pytest.mark.asyncio
async def test_challenge_403_escalates_after_one_request_end_to_end(monkeypatch, mock_browser):
    session = _Session(_Resp(403, _CHALLENGE_BODY))
    view = _client(_real_web(monkeypatch, session), mock_browser).for_source("minnano", SiteConfig())

    assert await view.get_html(_URL) == "<html>rendered</html>"
    assert len(session.calls) == 1
    assert await view.get_html(_URL) == "<html>rendered</html>"
    assert len(session.calls) == 1  # 记住了: 第二次不再直连


@pytest.mark.asyncio
async def test_challenge_with_cookie_escalates_end_to_end_and_carries_cookie(monkeypatch, mock_browser):
    session = _Session(_Resp(403, b"", {"cf-mitigated": "challenge"}))
    cfg = SiteConfig(cookie={"cf_clearance": "x"}, cookie_expires={"cf_clearance": _FAR_FUTURE})
    view = _client(_real_web(monkeypatch, session), mock_browser).for_source("javlibrary", cfg, needs_browser=True)

    assert await view.get_html(_URL) == "<html>rendered</html>"
    assert len(session.calls) == 1
    assert session.calls[0]["cookies"] == {"cf_clearance": "x"}
    assert mock_browser.get_page.await_args.kwargs["cookies"] == {"cf_clearance": "x"}


@pytest.mark.asyncio
async def test_off_mode_challenge_keeps_rotation_and_reports_challenge(monkeypatch, mock_browser):
    """无处可转 (off): 直连层不快速失败, 照旧轮换指纹, 最终以质询失败."""
    session = _Session(_Resp(403, _CHALLENGE_BODY))
    view = _client(_real_web(monkeypatch, session), mock_browser).for_source(
        "minnano", SiteConfig(use_browser=BrowserMode.OFF)
    )

    with pytest.raises(RequestError) as exc_info:
        await view.get_html(_URL)

    assert len(session.calls) == 4
    assert exc_info.value.reason is FailureReason.CLOUDFLARE_CHALLENGE
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_json_on_challenge_does_not_fail_fast(monkeypatch, mock_browser):
    session = _Session(_Resp(403, _CHALLENGE_BODY))
    view = _client(_real_web(monkeypatch, session), mock_browser).for_source("minnano", SiteConfig())

    with pytest.raises(RequestError):
        await view.get_json("https://www.javlibrary.com/api")

    assert len(session.calls) == 4


# ---------- 运行时接线 ----------


def test_challenge_memory_survives_network_stack_rebuild():
    from amane.app.runtime import build_network_stack
    from amane.config import HotSettings

    hot = HotSettings()
    first = build_network_stack(hot)
    first.browser.challenged_scopes.add("minnano")
    second = build_network_stack(hot, browser=first.browser)

    assert second.http_client._policy.memory.active("minnano")


def test_pool_usable_backend_reflects_engines(monkeypatch):
    from amane.net import browser as browser_module
    from amane.net.browser import BrowserPool

    pool = BrowserPool(
        default_backends=[BrowserBackendName.PATCHRIGHT],
        solver_url="http://127.0.0.1:8191",
        proxy=None,
        web_client=MagicMock(),
        timeout_ms=1000,
    )
    monkeypatch.setattr(browser_module, "module_available", lambda _m: False)
    assert pool.has_usable_backend() is False
    monkeypatch.setattr(browser_module, "module_available", lambda _m: True)
    assert pool.has_usable_backend() is True
    assert (
        BrowserPool(
            default_backends=[BrowserBackendName.SOLVER],
            solver_url="http://127.0.0.1:8191",
            proxy=None,
            web_client=MagicMock(),
            timeout_ms=1000,
        ).has_usable_backend()
        is True
    )


# ---------- (Q229) 浏览器池失败暂停 ----------


@pytest.mark.asyncio
async def test_paused_source_is_refused_before_the_rate_limiter(mock_web, mock_browser):
    from amane.net.errors import BROWSER_PAUSED_DETAIL

    mock_browser.paused = MagicMock(return_value=True)
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)

    with pytest.raises(RequestError) as exc_info:
        await view.get_html(_URL)

    assert exc_info.value.detail == BROWSER_PAUSED_DETAIL
    assert exc_info.value.reason is FailureReason.CLOUDFLARE_CHALLENGE
    mock_web.acquire.assert_not_awaited()
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_source_falls_back_to_direct_when_browser_is_paused(mock_web, mock_browser):
    mock_browser.paused = MagicMock(return_value=True)
    memory = ChallengeMemory()
    memory.add("minnano")
    mock_web.get_text.return_value = "<html>direct</html>"
    view = _client(mock_web, mock_browser, memory).for_source("minnano", SiteConfig())

    assert await view.get_html(_URL) == "<html>direct</html>"
    mock_browser.get_page.assert_not_awaited()
    assert "minnano" in memory  # 记忆照留
    # Q229 复审 6: 暂停期间的回退直连遇到质询要快速失败 (不换指纹重试拖时间)
    assert mock_web.get_text.await_args.kwargs["challenge_fails_fast"] is True


@pytest.mark.asyncio
async def test_connectivity_check_bypasses_the_pause(mock_web, mock_browser):
    from amane.net.challenge import pause_bypass

    seen: list[bool] = []

    def _paused(scope: str) -> bool:
        seen.append(pause_bypass.get())
        return not pause_bypass.get()  # 只有绕过标记打开时才放行

    mock_browser.paused = MagicMock(side_effect=_paused)
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)

    outcome = await view.check(_URL)

    assert outcome.ok
    mock_browser.get_page.assert_awaited()
    assert seen and all(seen)  # 暂停判断确实被问到, 且问的时候绕过标记都是开的
    assert pause_bypass.get() is False  # 检测结束后标记已还原


@pytest.mark.asyncio
async def test_login_check_bypasses_the_pause(mock_web, mock_browser):
    """Q229 复审 9: 登录检测 (check_login) 也是用户主动操作, 不受失败暂停限制, 结束后绕过标记还原."""
    from amane.crawlers.login_probe import LoginProbe, check_login
    from amane.net.challenge import pause_bypass

    seen: list[bool] = []

    def _paused(scope: str) -> bool:
        seen.append(pause_bypass.get())
        return not pause_bypass.get()

    mock_browser.paused = MagicMock(side_effect=_paused)
    mock_browser.get_page.return_value = ("<html>logout-marker</html>", None)
    view = _client(mock_web, mock_browser).for_source("javlibrary", SiteConfig(), needs_browser=True)
    probe = LoginProbe(path="/me", logged_in_markers=("logout-marker",), logged_out_markers=("login-form",))

    result = await check_login(view, probe, "https://jav.example", {}, {})

    assert result.reason is None
    mock_browser.get_page.assert_awaited()
    assert seen and all(seen)
    assert pause_bypass.get() is False
