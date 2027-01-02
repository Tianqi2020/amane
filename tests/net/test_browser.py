"""浏览器后端: 后端解析, 本地会话复用与挑战等待, solver 错误映射."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import types
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack
from typing import Any

import pytest
from structlog.testing import capture_logs

from amane.crawlers.queue_clock import QueueClock, bind_queue_clock
from amane.enums import BrowserBackendName
from amane.net import browser as browser_module
from amane.net.backends import fresh_session_scopes, solver_warmup_urls
from amane.net.browser import (
    DEFAULT_BACKEND_ORDER,
    BrowserPageResult,
    BrowserPool,
    SolverBackend,
    _Clearance,
    _Cookie,
    _is_loopback,
    _is_timeout,
    _LocalBackend,
    clearance_impersonate,
    clearance_retry_after,
    filter_clearance_cookies,
    is_selector_timeout,
    playwright_proxy,
    solver_proxy,
)
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, classify_request_error
from tests.helpers import LOAD_TOLERANT_TIMEOUT


class _Resp:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    @property
    def content(self) -> bytes:  # (fork) JSON 经 response_json 从字节解析
        if isinstance(self._payload, ValueError):
            return str(self._payload).encode()
        return json.dumps(self._payload).encode()


class _FakeWeb:
    """WebClient 的最小替代实现: 记录出站请求, 按编程应答."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        self.calls.append((method, url, kwargs))
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            return _Resp(result[1], result[0])
        return _Resp(result)


class _GatedWeb(_FakeWeb):
    """在指定 cmd 应答后挂起, 供测试交错 close."""

    def __init__(self, responses: list[object], *, gate_cmd: str = "request.get") -> None:
        super().__init__(responses)
        self.gate_cmd = gate_cmd
        self.get_answered = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        result = await super().request(method, url, **kwargs)
        if kwargs.get("json", {}).get("cmd") == self.gate_cmd:
            self.get_answered.set()
            await self.release.wait()
        return result


class _SolverWeb:
    """可注入应答的 solver 通道: 统计 ``request.get`` 的同时执行数, 令指定 cmd 的首次调用挂起.

    ``delay`` 是页面请求的应答滞后, 供测试在 ``request.get`` 上开出真实交错窗口.
    """

    def __init__(
        self,
        handler: Callable[[dict[str, Any]], object],
        *,
        delay: float = 0.0,
        gate_cmd: str | None = None,
    ) -> None:
        self._handler = handler
        self._delay = delay
        self._gate_cmd = gate_cmd
        self._gated = False
        self.calls: list[dict[str, Any]] = []
        self.max_simultaneous = 0
        self.running = 0
        self.gated = asyncio.Event()
        self.release = asyncio.Event()

    @property
    def requested_urls(self) -> list[str]:
        return [call["url"] for call in self.calls if call["cmd"] == "request.get"]

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        payload = kwargs["json"]
        self.calls.append(payload)
        tracked = payload["cmd"] == "request.get"
        if tracked:
            self.running += 1
            self.max_simultaneous = max(self.max_simultaneous, self.running)
        try:
            if payload["cmd"] == self._gate_cmd and not self._gated:
                self._gated = True
                self.gated.set()
                await self.release.wait()
            if tracked and self._delay:
                await asyncio.sleep(self._delay)
            result = self._handler(payload)
        finally:
            if tracked:
                self.running -= 1
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            return _Resp(result[1], result[0])
        return _Resp(result)


class _RecordingBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def get_page(self, url: str, **kwargs: Any) -> BrowserPageResult:
        self.calls.append((url, kwargs))
        return "<html>ok</html>", None

    async def close(self) -> None:
        self.closed = True


def _make_pool(backend: BrowserBackendName | Sequence[BrowserBackendName], *, timeout_ms: float = 1000) -> BrowserPool:
    backends = [backend] if isinstance(backend, BrowserBackendName) else list(backend)
    return BrowserPool(
        default_backends=backends,
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=_FakeWeb([]),  # type: ignore[arg-type]
        timeout_ms=timeout_ms,
    )


_P = BrowserBackendName.PATCHRIGHT
_C = BrowserBackendName.CAMOUFOX
_S = BrowserBackendName.SOLVER

_D = DEFAULT_BACKEND_ORDER
_BACKEND_CASES: list[
    tuple[list[BrowserBackendName], list[BrowserBackendName] | None, tuple[BrowserBackendName, ...]]
] = [
    # 全局非空: 所有网站用全局顺序, 网站自己的被忽略.
    ([_P], None, (_P,)),
    ([_P, _C, _S], None, (_P, _C, _S)),
    ([_P, _C, _P], [_S], (_P, _C)),
    ([_P, _C], [], (_P, _C)),
    # 全局为空 (或只有 off): 用网站自己的顺序.
    ([], [_C, _S], (_C, _S)),
    ([BrowserBackendName.OFF], [_C], (_C,)),
    ([], [_C, _C, BrowserBackendName.OFF], (_C,)),
    # 网站也没设: 内置默认顺序.
    ([], None, _D),
    ([], [], _D),
]


def test_default_backend_order():
    assert DEFAULT_BACKEND_ORDER == (
        BrowserBackendName.SOLVER,
        BrowserBackendName.PATCHRIGHT,
        BrowserBackendName.CAMOUFOX,
    )


@pytest.mark.parametrize(("default", "site", "expected"), _BACKEND_CASES)
def test_pool_resolve(
    default: list[BrowserBackendName],
    site: list[BrowserBackendName] | None,
    expected: tuple[BrowserBackendName, ...],
):
    pool = _make_pool(default)

    assert pool.resolve(site) == expected


class _ScriptedBackend:
    """按编程结果应答的后端: 记录被调用的次数."""

    def __init__(self, results: list[BrowserPageResult]) -> None:
        self._results = list(results)
        self.calls = 0
        self.closed = False

    async def get_page(self, url: str, **kwargs: Any) -> BrowserPageResult:
        self.calls += 1
        return self._results.pop(0) if len(self._results) > 1 else self._results[0]

    async def close(self) -> None:
        self.closed = True


_CHALLENGE_HTML = "<html><title>Just a moment...</title><script>window._cf_chl_opt={}</script></html>"
_TIMEOUT = RequestFailure(kind=FailureKind.TIMEOUT, message="browser timeout")


def _install(monkeypatch: pytest.MonkeyPatch, pool: BrowserPool, backends: dict[BrowserBackendName, Any]) -> None:
    monkeypatch.setattr(pool, "_create", lambda name: backends[name])


@pytest.mark.asyncio
async def test_pool_fails_over_in_order(monkeypatch: pytest.MonkeyPatch):
    """前一个后端失败 (超时 / 拿到挑战页) 就换下一个, 直到拿到正常正文."""
    pool = _make_pool([_P, _C, _S])
    patchright = _ScriptedBackend([(None, _TIMEOUT)])
    camoufox = _ScriptedBackend([(_CHALLENGE_HTML, None)])
    solver = _ScriptedBackend([("<html>ok</html>", None)])
    _install(monkeypatch, pool, {_P: patchright, _C: camoufox, _S: solver})

    result = await pool.get_page("https://a.example/", scope="site-a")

    assert result == ("<html>ok</html>", None)
    assert (patchright.calls, camoufox.calls, solver.calls) == (1, 1, 1)


@pytest.mark.asyncio
async def test_pool_remembers_working_backend_per_scope(monkeypatch: pytest.MonkeyPatch):
    """来源记住上次成功的后端, 下次从它开始; 别的来源仍从头试."""
    pool = _make_pool([_P, _S])
    patchright = _ScriptedBackend([(None, _TIMEOUT)])
    solver = _ScriptedBackend([("<html>ok</html>", None)])
    _install(monkeypatch, pool, {_P: patchright, _S: solver})

    await pool.get_page("https://a.example/1", scope="site-a")
    await pool.get_page("https://a.example/2", scope="site-a")
    await pool.get_page("https://b.example/1", scope="site-b")

    assert patchright.calls == 2  # site-a 第一次 + site-b 第一次
    assert solver.calls == 3


@pytest.mark.asyncio
async def test_pool_falls_back_when_preferred_backend_breaks(monkeypatch: pytest.MonkeyPatch):
    """记住的后端失效后照顺序继续往下试, 并改记新成功的后端."""
    pool = _make_pool([_P, _S])
    patchright = _ScriptedBackend([(None, _TIMEOUT), ("<html>p</html>", None)])
    solver = _ScriptedBackend([("<html>s</html>", None), (None, _TIMEOUT)])
    _install(monkeypatch, pool, {_P: patchright, _S: solver})

    first = await pool.get_page("https://a.example/1", scope="site-a")
    second = await pool.get_page("https://a.example/2", scope="site-a")
    third = await pool.get_page("https://a.example/3", scope="site-a")

    assert [first[0], second[0], third[0]] == ["<html>s</html>", "<html>p</html>", "<html>p</html>"]


@pytest.mark.asyncio
async def test_pool_does_not_fail_over_on_engine_independent_block(monkeypatch: pytest.MonkeyPatch):
    """登录页等与引擎无关的拦截不切换后端: 交还正文由上层归类."""
    pool = _make_pool([_P, _S])
    login = "<html>お住まいの地域からはご利用になれません</html>"
    patchright = _ScriptedBackend([(login, None)])
    solver = _ScriptedBackend([("<html>ok</html>", None)])
    _install(monkeypatch, pool, {_P: patchright, _S: solver})

    result = await pool.get_page("https://a.example/", scope="site-a")

    assert result == (login, None)
    assert solver.calls == 0


@pytest.mark.asyncio
async def test_pool_returns_last_outcome_when_all_fail(monkeypatch: pytest.MonkeyPatch):
    """全部失败: 拿到过挑战页就交还挑战页正文, 否则交还最后一个失败."""
    pool = _make_pool([_P, _C])
    _install(
        monkeypatch,
        pool,
        {_P: _ScriptedBackend([(None, _TIMEOUT)]), _C: _ScriptedBackend([(_CHALLENGE_HTML, None)])},
    )
    assert await pool.get_page("https://a.example/", scope="site-a") == (_CHALLENGE_HTML, None)

    other = _make_pool([_C, _P])
    _install(
        monkeypatch,
        other,
        {_P: _ScriptedBackend([(None, _TIMEOUT)]), _C: _ScriptedBackend([(_CHALLENGE_HTML, None)])},
    )
    assert await other.get_page("https://a.example/", scope="site-a") == (_CHALLENGE_HTML, None)

    failures = _make_pool([_P, _C])
    other_failure = RequestFailure(kind=FailureKind.UNEXPECTED, message="boom")
    _install(
        monkeypatch,
        failures,
        {_P: _ScriptedBackend([(None, _TIMEOUT)]), _C: _ScriptedBackend([(None, other_failure)])},
    )
    assert await failures.get_page("https://a.example/", scope="site-a") == (None, other_failure)


@pytest.mark.asyncio
async def test_pool_does_not_fail_over_on_selector_timeout(monkeypatch: pytest.MonkeyPatch):
    """选择器等待超时直接交还, 不切换后端, 也不改记住的后端."""
    pool = _make_pool([_P, _S])
    selector_timeout = RequestFailure(kind=FailureKind.TIMEOUT, message="browser selector timeout: #x")
    patchright = _ScriptedBackend([(None, selector_timeout)])
    solver = _ScriptedBackend([("<html>ok</html>", None)])
    _install(monkeypatch, pool, {_P: patchright, _S: solver})

    result = await pool.get_page("https://a.example/", scope="site-a", wait_for="#x")

    assert result == (None, selector_timeout)
    assert solver.calls == 0
    assert "site-a" not in pool._preferred


@pytest.mark.asyncio
async def test_pool_treats_backend_exception_as_failure(monkeypatch: pytest.MonkeyPatch):
    """后端创建或运行抛异常记为该后端失败, 继续下一个."""
    pool = _make_pool([_P, _S])

    class _Boom:
        async def get_page(self, url: str, **kwargs: Any) -> BrowserPageResult:
            raise ModuleNotFoundError("patchright")

    solver = _ScriptedBackend([("<html>ok</html>", None)])
    _install(monkeypatch, pool, {_P: _Boom(), _S: solver})

    assert await pool.get_page("https://a.example/", scope="site-a") == ("<html>ok</html>", None)


@pytest.mark.asyncio
async def test_local_backend_selector_timeout_is_marked():
    page = _FakePage(["<html>ok</html>"])
    page.raise_on_selector = TimeoutError()
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a", wait_for="#x")

    assert html is None
    assert is_selector_timeout(failure)
    assert failure is not None and failure.message == "browser selector timeout: #x"


_POOL_UNAVAILABLE_CASES: list[tuple[BrowserBackendName | list[BrowserBackendName], bool, str]] = [
    (BrowserBackendName.CAMOUFOX, True, "browser pool closed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("backend", "closed", "message"), _POOL_UNAVAILABLE_CASES)
async def test_pool_unavailable_returns_structured_failure(
    backend: BrowserBackendName | list[BrowserBackendName], closed: bool, message: str
):
    pool = _make_pool(backend)
    if closed:
        await pool.close()

    html, failure = await pool.get_page("https://example.com/", scope="site")

    assert html is None
    assert failure is not None
    assert (failure.kind, failure.message) == (FailureKind.UNEXPECTED, message)


@pytest.mark.asyncio
async def test_pool_reuses_created_backend_and_applies_timeout(monkeypatch: pytest.MonkeyPatch):
    pool = _make_pool(BrowserBackendName.CAMOUFOX, timeout_ms=4321)
    backend = _RecordingBackend()
    created: list[BrowserBackendName] = []

    def _fake_create(name: BrowserBackendName) -> _RecordingBackend:
        created.append(name)
        return backend

    monkeypatch.setattr(pool, "_create", _fake_create)

    first = await pool.get_page("https://a.example/", scope="site-a")
    second = await pool.get_page("https://b.example/", scope="site-b", timeout=99)

    assert first == ("<html>ok</html>", None)
    assert second == ("<html>ok</html>", None)
    assert created == [BrowserBackendName.CAMOUFOX]
    assert [call[1]["timeout"] for call in backend.calls] == [4321, 99]
    assert [call[1]["scope"] for call in backend.calls] == ["site-a", "site-b"]

    await pool.close()
    assert backend.closed is True


class _FakePage:
    def __init__(self, contents: list[str], *, content_failures: int = 0) -> None:
        self.contents = contents
        self.closed = False
        self.waited: list[str] = []
        self.idle_waits: list[tuple[str, float]] = []
        self.raise_on_goto: BaseException | None = None
        self.raise_on_idle: BaseException | None = None
        self.raise_on_selector: BaseException | None = None
        self.content_error: BaseException | None = None
        self.fail_content_on_call: int | None = None
        self._content_calls = 0
        self._content_failures = content_failures

    async def goto(self, url: str, *, timeout: float, wait_until: str) -> None:
        if self.raise_on_goto is not None:
            raise self.raise_on_goto

    async def content(self) -> str:
        self._content_calls += 1
        if self.fail_content_on_call == self._content_calls:
            raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
        if self.content_error is not None:
            raise self.content_error
        if self._content_failures > 0:
            self._content_failures -= 1
            raise RuntimeError("execution context destroyed")
        return self.contents[0] if len(self.contents) == 1 else self.contents.pop(0)

    async def wait_for_load_state(self, state: str, *, timeout: float) -> None:
        self.idle_waits.append((state, timeout))
        if self.raise_on_idle is not None:
            raise self.raise_on_idle

    async def wait_for_selector(self, selector: str, *, timeout: float) -> None:
        self.waited.append(selector)
        if self.raise_on_selector is not None:
            raise self.raise_on_selector

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage, proxy: dict[str, str] | None = None) -> None:
        self.page = page
        self.proxy = proxy
        self.closed = False
        self.cookies: list[_Cookie] = []
        self.headers: dict[str, str] = {}
        self.pages = 0

    async def add_cookies(self, cookies: Sequence[_Cookie]) -> None:
        self.cookies = list(cookies)

    async def set_extra_http_headers(self, headers: dict[str, str]) -> None:
        self.headers = headers

    async def new_page(self) -> _FakePage:
        self.pages += 1
        return self.page

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self.page = page
        self.contexts: list[_FakeContext] = []

    async def new_context(self, *, proxy: dict[str, str] | None = None) -> _FakeContext:
        context = _FakeContext(self.page, proxy)
        self.contexts.append(context)
        return context


class _FakeLocalBackend(_LocalBackend):
    """替代实现: 跳过真实浏览器启动, 记录退出栈是否释放."""

    def __init__(self, page: _FakePage, *, idle_timeout: float = 0) -> None:
        super().__init__(proxy=None, default_timeout=1000, idle_timeout=idle_timeout)
        self.browser = _FakeBrowser(page)
        self.closed_browsers = 0
        self.close_started = asyncio.Event()
        self.close_gate = asyncio.Event()
        self.close_gate.set()
        self.browser_closed = asyncio.Event()

    async def _launch(self, stack: AsyncExitStack) -> _FakeBrowser:
        stack.push_async_callback(self._mark_closed)
        return self.browser

    async def _mark_closed(self) -> None:
        self.close_started.set()
        await self.close_gate.wait()
        self.closed_browsers += 1
        self.browser_closed.set()


@pytest.mark.asyncio
async def test_local_backend_reuses_context_per_scope(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("amane.net.browser._CHALLENGE_POLL_S", 0.0)
    page = _FakePage(["<html>ok</html>"])
    backend = _FakeLocalBackend(page)

    await backend.get_page("https://a.example/1", scope="site-a", cookies={"x": "1"}, headers={"R": "1"})
    await backend.get_page("https://a.example/2", scope="site-a")
    await backend.get_page("https://b.example/1", scope="site-b")

    assert len(backend.browser.contexts) == 2
    assert backend.browser.contexts[0].cookies == [{"name": "x", "value": "1", "url": "https://a.example/1"}]
    assert backend.browser.contexts[0].headers == {"R": "1"}
    assert page.closed is True


@pytest.mark.asyncio
async def test_local_backend_waits_for_challenge_to_clear(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("amane.net.browser._CHALLENGE_POLL_S", 0.0)
    page = _FakePage(["just a moment... cloudflare", "just a moment... cloudflare", "<html>solved</html>"])
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a")

    assert (html, failure) == ("<html>solved</html>", None)


@pytest.mark.asyncio
async def test_local_backend_retries_transient_content_read_failure(monkeypatch: pytest.MonkeyPatch):
    """导航瞬间读正文失败 (execution context destroyed) 不视为空页."""
    monkeypatch.setattr("amane.net.browser._CHALLENGE_POLL_S", 0.0)
    page = _FakePage(["<html>solved</html>"], content_failures=2)
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a", timeout=5000)

    assert (html, failure) == ("<html>solved</html>", None)


@pytest.mark.asyncio
async def test_local_backend_waits_network_idle_before_reading():
    """挑战消解后等网络静默再读正文; 预算取静默上限与剩余时限的较小者."""
    page = _FakePage(["<html>ok</html>"])
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page(
        "https://a.example/", scope="site-a", timeout=10000, network_idle_timeout=3000
    )

    assert (html, failure) == ("<html>ok</html>", None)
    assert page.idle_waits == [("networkidle", 3000)]


@pytest.mark.asyncio
async def test_local_backend_caps_idle_budget_by_remaining_deadline(monkeypatch: pytest.MonkeyPatch):
    page = _FakePage(["<html>ok</html>"])
    backend = _FakeLocalBackend(page)
    monkeypatch.setattr("amane.net.browser._remaining_ms", lambda deadline: 42.0)

    await backend.get_page("https://a.example/", scope="site-a", network_idle_timeout=3000)

    assert page.idle_waits == [("networkidle", 42.0)]


@pytest.mark.asyncio
async def test_local_backend_keeps_content_when_idle_wait_times_out():
    """挑战页与长轮询永远不 idle; 到点按已消解挑战的正文继续."""
    page = _FakePage(["<html>ok</html>"])
    page.raise_on_idle = TimeoutError()
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page(
        "https://a.example/", scope="site-a", timeout=10000, network_idle_timeout=3000
    )

    assert (html, failure) == ("<html>ok</html>", None)


@pytest.mark.asyncio
async def test_local_backend_falls_back_when_reread_fails_after_idle():
    """静默期间发生导航, 重读撞上框架重建时沿用已消解挑战的正文."""
    page = _FakePage(["<html>ok</html>"])
    page.fail_content_on_call = 2
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page(
        "https://a.example/", scope="site-a", timeout=10000, network_idle_timeout=3000
    )

    assert (html, failure) == ("<html>ok</html>", None)


@pytest.mark.asyncio
async def test_local_backend_reports_unresolved_challenge(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("amane.net.browser._CHALLENGE_POLL_S", 0.0)
    page = _FakePage(["just a moment... cloudflare"])
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a", timeout=50)

    assert html is None
    assert failure is not None
    assert (failure.kind, failure.reason) == (FailureKind.UNEXPECTED, FailureReason.CLOUDFLARE_CHALLENGE)


@pytest.mark.asyncio
async def test_local_backend_maps_timeout():
    page = _FakePage(["<html>ok</html>"])
    page.raise_on_goto = TimeoutError()
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None
    assert failure.kind == FailureKind.TIMEOUT


@pytest.mark.asyncio
async def test_local_backend_close_releases_browser():
    backend = _FakeLocalBackend(_FakePage(["<html>ok</html>"]))
    await backend.get_page("https://a.example/", scope="site-a")

    await backend.close()

    assert backend.closed_browsers == 1


# 类名必须是 TimeoutError: 引擎超时不继承内建异常, _is_timeout 按类名识别.
_EngineTimeout = type("TimeoutError", (Exception,), {})


_UNREADABLE_CASES: list[tuple[BaseException, FailureKind]] = [
    (RuntimeError("execution context destroyed"), FailureKind.UNEXPECTED),
    (_EngineTimeout("engine timeout"), FailureKind.TIMEOUT),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "expected_kind"), _UNREADABLE_CASES, ids=["runtime-error", "engine-timeout"])
async def test_local_backend_unreadable_page_maps_failure(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, expected_kind: FailureKind
):
    """整个等待期读不到正文: 按底层异常归为 UNEXPECTED 或 TIMEOUT, 不冒充挑战."""
    monkeypatch.setattr("amane.net.browser._CHALLENGE_POLL_S", 0.0)
    page = _FakePage(["<html>never</html>"])
    page.content_error = error
    backend = _FakeLocalBackend(page)

    html, failure = await backend.get_page("https://a.example/", scope="site-a", timeout=50)

    assert html is None
    assert failure is not None
    assert failure.kind is expected_kind
    assert "browser page unreadable" in failure.message


@pytest.mark.asyncio
async def test_local_backend_idle_closes_browser():
    backend = _FakeLocalBackend(_FakePage(["<html>ok</html>"]), idle_timeout=0.01)

    await backend.get_page("https://a.example/", scope="site-a")

    await asyncio.wait_for(backend.browser_closed.wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    assert backend.closed_browsers == 1


@pytest.mark.asyncio
async def test_local_backend_idle_close_not_interrupted_by_new_request():
    """关闭途中到来的新请求不得中断退出清理, 旧栈须完整关闭一次."""
    backend = _FakeLocalBackend(_FakePage(["<html>ok</html>"]), idle_timeout=0.01)
    backend.close_gate.clear()

    await backend.get_page("https://a.example/", scope="site-a")
    await asyncio.wait_for(backend.close_started.wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    second = asyncio.create_task(backend.get_page("https://b.example/", scope="site-b"))
    await asyncio.sleep(0)
    backend.close_gate.set()

    assert await second == ("<html>ok</html>", None)
    assert backend.closed_browsers == 1


@pytest.mark.asyncio
async def test_local_backend_closed_rejects_restart():
    backend = _FakeLocalBackend(_FakePage(["<html>ok</html>"]))
    await backend.get_page("https://a.example/", scope="site-a")

    await backend.close()
    html, failure = await backend.get_page("https://b.example/", scope="site-b")

    assert html is None
    assert failure is not None
    assert failure.message == "browser backend closed"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError(), True),
        (_EngineTimeout("engine"), True),
        (RuntimeError("boom"), False),
    ],
    ids=["builtin", "engine-class-name", "unrelated"],
)
def test_is_timeout(error: BaseException, expected: bool):
    """playwright 的 TimeoutError 不继承内建异常, 按类名识别."""
    assert _is_timeout(error) is expected


# solver: cmd 序列, 会话复用, 缺失会话重建, 错误映射.

_SOLVER_OK = {"status": "ok", "solution": {"response": "<html>ok</html>", "status": 200}}
_SOLVER_BAD = {"status": "error", "message": "Challenge not solved"}


def _make_solver(responses: list[object]) -> tuple[SolverBackend, _FakeWeb]:
    web = _FakeWeb(responses)
    return SolverBackend(web_provider=lambda: web, url="http://solver.test:8191/", default_timeout=1000), web  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_solver_creates_session_and_reuses_it():
    solver, web = _make_solver([{"status": "ok"}, _SOLVER_OK, _SOLVER_OK])

    first = await solver.get_page("https://a.example/1", scope="site-a")
    second = await solver.get_page("https://a.example/2", scope="site-a")

    assert first == ("<html>ok</html>", None)
    assert second == ("<html>ok</html>", None)
    assert [(call[0], call[2]["json"]["cmd"]) for call in web.calls] == [
        ("POST", "sessions.create"),
        ("POST", "request.get"),
        ("POST", "request.get"),
    ]
    assert [call[2]["json"].get("session") for call in web.calls] == ["site-a", "site-a", "site-a"]
    assert all(call[1] == "http://solver.test:8191/v1" for call in web.calls)
    assert all(call[2]["use_proxy"] is False for call in web.calls)
    assert all(call[2]["max_attempts"] == 1 for call in web.calls)


@pytest.mark.asyncio
async def test_solver_tolerates_existing_session():
    solver, web = _make_solver([{"status": "error", "message": "Session already exists"}, _SOLVER_OK])

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert (html, failure) == ("<html>ok</html>", None)
    assert [call[2]["json"]["cmd"] for call in web.calls] == ["sessions.create", "request.get"]


@pytest.mark.asyncio
async def test_solver_recreates_missing_session_once():
    solver, web = _make_solver(
        [{"status": "ok"}, {"status": "error", "message": "Session not found"}, {"status": "ok"}, _SOLVER_OK]
    )

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert (html, failure) == ("<html>ok</html>", None)
    assert [call[2]["json"]["cmd"] for call in web.calls] == [
        "sessions.create",
        "request.get",
        "sessions.create",
        "request.get",
    ]


_SOLVER_FAILURES: list[tuple[object, FailureKind, FailureReason]] = [
    (
        {"status": "error", "message": "Challenge not solved"},
        FailureKind.UNEXPECTED,
        FailureReason.CLOUDFLARE_CHALLENGE,
    ),
    ({"status": "error", "message": "Timeout after 60000 ms"}, FailureKind.TIMEOUT, FailureReason.TIMEOUT),
    ({"status": "error", "message": "unexpected"}, FailureKind.UNEXPECTED, FailureReason.UNEXPECTED),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "kind", "reason"), _SOLVER_FAILURES)
async def test_solver_maps_errors(payload: object, kind: FailureKind, reason: FailureReason):
    solver, _ = _make_solver([{"status": "ok"}, payload])

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None
    assert failure.kind == kind
    assert classify_request_error(failure) is reason


@pytest.mark.asyncio
async def test_solver_forwards_http_failure():
    failure = RequestFailure(kind=FailureKind.CURL, message="connection refused")
    solver, _ = _make_solver([RequestError("http://solver.test:8191/v1", failure)])

    html, returned = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert returned == dataclasses.replace(failure, solver_unreachable=True)  # (fork) R-57: 连不上过盾服务另记一笔


_SOLVER_MALFORMED: list[tuple[object, str]] = [
    ({"status": "ok"}, "solver response has no solution"),
    ({"status": "ok", "solution": {"response": 123}}, "solver solution has no response"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "message"), _SOLVER_MALFORMED)
async def test_solver_rejects_malformed_success(payload: object, message: str):
    solver, _ = _make_solver([{"status": "ok"}, payload])

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None
    assert (failure.kind, failure.message) == (FailureKind.UNEXPECTED, message)


@pytest.mark.asyncio
async def test_solver_closed_rejects_request():
    solver, _ = _make_solver([])

    await solver.close()
    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None
    assert failure.message == "solver backend closed"


_SOLVER_CLOSE_RACE_CASES: list[tuple[str, list[object], list[str]]] = [
    (
        "request.get",
        [{"status": "ok"}, {"status": "error", "message": "Session not found"}, {"status": "ok"}],
        ["sessions.create", "request.get", "sessions.destroy"],
    ),
    ("sessions.create", [{"status": "ok"}, {"status": "ok"}], ["sessions.create", "sessions.destroy"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gate_cmd", "responses", "expected_cmds"),
    _SOLVER_CLOSE_RACE_CASES,
    ids=["before-session-retry", "after-session-create"],
)
async def test_solver_close_race_stops_session_lifecycle(
    gate_cmd: str, responses: list[object], expected_cmds: list[str]
):
    """close 与请求交错: 不重建 / 回收会话, 且不再写回 _sessions."""
    web = _GatedWeb(responses, gate_cmd=gate_cmd)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
    )
    task = asyncio.create_task(solver.get_page("https://a.example/", scope="site-a"))

    await web.get_answered.wait()
    await solver.close()
    web.release.set()

    html, failure = await task

    assert html is None
    assert failure is not None
    assert failure.message == "solver backend closed"
    assert solver._sessions == set()
    assert [call[2]["json"]["cmd"] for call in web.calls] == expected_cmds


@pytest.mark.asyncio
async def test_solver_close_destroys_all_sessions():
    solver, web = _make_solver(
        [
            {"status": "ok"},
            _SOLVER_OK,
            {"status": "ok"},
            _SOLVER_OK,
            {"status": "ok"},
            {"status": "ok"},
        ]
    )

    await solver.get_page("https://a.example/", scope="site-a")
    await solver.get_page("https://b.example/", scope="site-b")
    await solver.close()

    destroyed = {call[2]["json"]["session"] for call in web.calls if call[2]["json"]["cmd"] == "sessions.destroy"}
    assert destroyed == {"site-a", "site-b"}


# solver 同会话互斥: FlareSolverr 的会话是一张浏览器标签, 同会话并发会让两个调用方读到同一份正文.


def _solver_responder(payload: dict[str, Any]) -> dict[str, Any]:
    """``sessions.create`` / ``sessions.destroy`` 应答 ok, 页面请求应答按 URL 可辨识的正文."""
    if payload["cmd"] in {"sessions.create", "sessions.destroy"}:
        return {"status": "ok"}
    return {"status": "ok", "solution": {"response": f"<html>{payload['url']}</html>", "status": 200}}


_SOLVER_PARALLEL_CASES: list[tuple[str, tuple[tuple[str, str], ...], int]] = [
    ("同一来源", (("https://a.example/1", "site-a"), ("https://a.example/2", "site-a")), 1),
    ("两个来源", (("https://a.example/1", "site-a"), ("https://b.example/1", "site-b")), 2),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requests", "max_simultaneous"),
    [case[1:] for case in _SOLVER_PARALLEL_CASES],
    ids=[case[0] for case in _SOLVER_PARALLEL_CASES],
)
async def test_solver_serializes_requests_within_scope(requests: tuple[tuple[str, str], ...], max_simultaneous: int):
    """应答滞后开出交错窗口: 同 scope 至多一个请求同时执行, 不同 scope 不受限; 正文不串号."""
    web = _SolverWeb(_solver_responder, delay=0.01)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    pages = await asyncio.gather(*(solver.get_page(url, scope=scope) for url, scope in requests))

    assert web.max_simultaneous == max_simultaneous
    assert web.requested_urls == [url for url, _ in requests]
    assert pages == [(f"<html>{url}</html>", None) for url, _ in requests]


@pytest.mark.asyncio
async def test_solver_releases_scope_lock_on_session_failure():
    """会话建立失败 (连不上服务) 也释放互斥: 已在排队的同来源请求随后恢复, 而不是永久等待."""
    unreachable = RequestError("http://solver.test:8191/v1", RequestFailure(kind=FailureKind.CURL, message="boom"))
    responses: list[object] = [unreachable, {"status": "ok"}, _SOLVER_OK]
    web = _SolverWeb(lambda payload: responses.pop(0))
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    failed, recovered = await asyncio.wait_for(
        asyncio.gather(
            solver.get_page("https://a.example/1", scope="site-a"),
            solver.get_page("https://a.example/2", scope="site-a"),
        ),
        timeout=5,
    )

    assert failed[0] is None
    assert failed[1] is not None
    assert failed[1].message == "boom"
    assert recovered == ("<html>ok</html>", None)
    assert [call["cmd"] for call in web.calls] == ["sessions.create", "sessions.create", "request.get"]


@pytest.mark.asyncio
async def test_solver_requests_without_session_when_service_refuses_sessions():
    """服务不支持会话命令 (trawl 1.x 回 400 信封): 该来源改为不带会话请求, 且不再尝试建会话."""
    unsupported = (400, {"status": "error", "message": "url must be a non-empty string", "version": "2.0.0"})

    def handler(payload: dict[str, Any]) -> object:
        return unsupported if payload["cmd"] == "sessions.create" else _SOLVER_OK

    web = _SolverWeb(handler)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    first = await solver.get_page("https://a.example/1", scope="site-a")
    second = await solver.get_page("https://a.example/2", scope="site-a")

    assert first == second == ("<html>ok</html>", None)
    assert [call["cmd"] for call in web.calls] == ["sessions.create", "request.get", "request.get"]
    assert all("session" not in call for call in web.calls if call["cmd"] == "request.get")

    await solver.close()
    assert [call["cmd"] for call in web.calls].count("sessions.destroy") == 0


def _sessionless_handler(payload: dict[str, Any]) -> object:
    if payload["cmd"] == "sessions.create":
        return (400, {"status": "error", "message": "unsupported"})
    return _SOLVER_OK


@pytest.mark.asyncio
async def test_solver_sessionless_scope_runs_in_parallel():
    """服务不支持会话时, 同一来源的请求不再串行 (探测之后不占 scope 锁)."""
    web = _SolverWeb(_sessionless_handler, delay=0.02)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000, concurrency=4)  # type: ignore[arg-type]

    await solver.get_page("https://a.example/0", scope="site-a")  # 探测, 确认无会话
    pages = await asyncio.gather(*(solver.get_page(f"https://a.example/{i}", scope="site-a") for i in range(1, 5)))

    assert all(page == ("<html>ok</html>", None) for page in pages)
    assert web.max_simultaneous == 4


@pytest.mark.asyncio
async def test_solver_sessionless_probe_queue_does_not_stay_serial():
    """探测期间排队的同来源请求, 在确认无会话后一并并行."""
    web = _SolverWeb(_sessionless_handler, delay=0.02)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000, concurrency=4)  # type: ignore[arg-type]

    await asyncio.gather(*(solver.get_page(f"https://a.example/{i}", scope="site-a") for i in range(4)))

    assert web.max_simultaneous >= 3
    assert [c["cmd"] for c in web.calls].count("sessions.create") == 1


@pytest.mark.asyncio
async def test_solver_with_session_stays_serial_even_with_high_concurrency():
    web = _SolverWeb(_solver_responder, delay=0.01)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000, concurrency=8)  # type: ignore[arg-type]

    await asyncio.gather(*(solver.get_page(f"https://a.example/{i}", scope="site-a") for i in range(4)))

    assert web.max_simultaneous == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 3])
async def test_solver_concurrency_respects_configured_limit(limit: int):
    web = _SolverWeb(_sessionless_handler, delay=0.02)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        concurrency=limit,
    )
    await solver.get_page("https://a.example/probe", scope="site-a")

    await asyncio.gather(*(solver.get_page(f"https://a.example/{i}", scope="site-a") for i in range(8)))

    assert web.max_simultaneous == limit


_CF_PAGE = "<html><script>window._cf_chl_opt = {};</script>Just a moment...</html>"


def _clearance_ok(url_body: str = "ok") -> dict[str, Any]:
    return {
        "status": "ok",
        "solution": {
            "response": f"<html>{url_body}</html>",
            "status": 200,
            "userAgent": "Mozilla/5.0 (Macintosh; rv:150.0) Gecko/20100101 Firefox/150.0",
            "cookies": [
                {"name": "cf_clearance", "value": "abc", "domain": ".javlibrary.com"},
                {"name": "_jdb_session", "value": "zzz", "domain": "javdb.com"},
            ],
        },
    }


class _FakeFetcher:
    def __init__(self, results: Sequence[object]) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, str, dict[str, str], str, str | None]] = []
        self.timeouts: list[float] = []

    async def __call__(
        self, url: str, ua: str, cookies: Any, impersonate: str, proxy: str | None, timeout_s: float
    ) -> tuple[int, str]:
        self.calls.append((url, ua, dict(cookies), impersonate, proxy))
        self.timeouts.append(timeout_s)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]


def _clearance_solver(web: _SolverWeb, fetcher: _FakeFetcher, **kwargs: Any) -> SolverBackend:
    return SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        reuse_clearance=kwargs.pop("reuse_clearance", True),
        clearance_fetcher=fetcher,
        **kwargs,
    )


def _sessionless_clearance_handler(payload: dict[str, Any]) -> object:
    if payload["cmd"] == "sessions.create":
        return (400, {"status": "error", "message": "unsupported"})
    return _clearance_ok(payload["url"])


@pytest.mark.asyncio
async def test_solver_clearance_reused_without_calling_solver():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>direct</html>")])
    solver = _clearance_solver(web, fetcher, reuse_proxy="")

    first = await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    second = await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert first[0] == "<html>https://www.javlibrary.com/a</html>"
    assert second == ("<html>direct</html>", None)
    assert web.requested_urls == ["https://www.javlibrary.com/a"]
    url, ua, cookies, impersonate, proxy = fetcher.calls[0]
    assert url == "https://www.javlibrary.com/b"
    assert "Firefox" in ua
    assert cookies == {"cf_clearance": "abc"}  # 别站 cookie 已过滤
    assert impersonate == "firefox"
    assert proxy is None


@pytest.mark.asyncio
async def test_solver_clearance_passes_configured_proxy():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>direct</html>")])
    solver = _clearance_solver(web, fetcher, reuse_proxy="http://127.0.0.1:1")

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert fetcher.calls[0][4] == "http://127.0.0.1:1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [(200, _CF_PAGE), (403, "forbidden"), (503, "x"), RuntimeError("net down")],
    ids=["challenge-body", "403", "503", "network-error"],
)
async def test_solver_clearance_failure_falls_back_and_refreshes(outcome: object):
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([outcome, (200, "<html>direct2</html>")])
    solver = _clearance_solver(web, fetcher)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    second = await solver.get_page("https://www.javlibrary.com/b", scope="jl")
    third = await solver.get_page("https://www.javlibrary.com/c", scope="jl")

    assert second == ("<html>https://www.javlibrary.com/b</html>", None)  # 回退 solver
    assert third == ("<html>direct2</html>", None)  # solver 成功后重新记下
    assert web.requested_urls == ["https://www.javlibrary.com/a", "https://www.javlibrary.com/b"]


@pytest.mark.asyncio
async def test_solver_clearance_disabled_never_reuses():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([])
    solver = _clearance_solver(web, fetcher, reuse_clearance=False)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert fetcher.calls == []
    assert len(web.requested_urls) == 2


@pytest.mark.asyncio
async def test_solver_clearance_not_recorded_without_matching_cookie_or_known_ua():
    def handler(payload: dict[str, Any]) -> object:
        if payload["cmd"] == "sessions.create":
            return (400, {"status": "error", "message": "unsupported"})
        data = _clearance_ok()
        data["solution"]["userAgent"] = "curl/8"  # 认不出族
        return data

    web = _SolverWeb(handler)
    fetcher = _FakeFetcher([])
    solver = _clearance_solver(web, fetcher)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert fetcher.calls == []

    other = _clearance_solver(_SolverWeb(_sessionless_clearance_handler), fetcher)
    await other.get_page("https://other.example/a", scope="o")  # cookie 域都不匹配
    await other.get_page("https://other.example/b", scope="o")
    assert fetcher.calls == []


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        ("Mozilla/5.0 (Macintosh; rv:150.0) Gecko/20100101 Firefox/150.0", "firefox"),
        ("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36", "chrome"),
        ("Mozilla/5.0 AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0", "chrome"),
        ("Mozilla/5.0 (iPhone) AppleWebKit Safari/604.1", None),
        ("curl/8", None),
    ],
)
def test_clearance_impersonate_family(ua: str, expected: str | None):
    assert clearance_impersonate(ua) == expected


def test_filter_clearance_cookies_by_domain():
    cookies = [
        {"name": "a", "value": "1", "domain": ".javlibrary.com"},
        {"name": "b", "value": "2", "domain": "www.javlibrary.com"},
        {"name": "c", "value": "3", "domain": "javdb.com"},
        {"name": "d", "value": "4", "domain": "evil-javlibrary.com"},
        {"name": "e", "value": "5"},
    ]
    kept = filter_clearance_cookies(cookies, "www.javlibrary.com")
    assert [c["name"] for c in kept] == ["a", "b"]


@pytest.mark.asyncio
async def test_solver_clearance_not_recorded_without_cf_clearance():
    """没有 cf_clearance 说明页面没过盾 (JS 渲染站), 直连只会拿到原始 HTML: 不记录."""

    def handler(payload: dict[str, Any]) -> object:
        if payload["cmd"] == "sessions.create":
            return (400, {"status": "error", "message": "unsupported"})
        data = _clearance_ok()
        data["solution"]["cookies"] = [{"name": "sid", "value": "1", "domain": ".javlibrary.com"}]
        return data

    web = _SolverWeb(handler)
    fetcher = _FakeFetcher([])
    solver = _clearance_solver(web, fetcher)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert fetcher.calls == []
    assert len(web.requested_urls) == 2


@pytest.mark.asyncio
async def test_solver_clearance_retries_reuse_once_when_refreshed_while_queued():
    """复用失败后若 clearance 已被别的请求刷新, 拿到信号量后先再试一次直连, 命中就不打 solver."""
    web = _SolverWeb(_sessionless_clearance_handler)
    holder: dict[str, SolverBackend] = {}

    class _RefreshingFetcher(_FakeFetcher):
        async def __call__(
            self, url: str, ua: str, cookies: Any, impersonate: str, proxy: str | None, timeout_s: float
        ):
            if not self.calls:
                # 本次判定失效之前, 别的请求已刷新了记录.
                holder["s"]._clearances["jl"] = _Clearance(
                    [{"name": "cf_clearance", "value": "new", "domain": ".javlibrary.com"}], "Firefox", time.monotonic()
                )
            return await super().__call__(url, ua, cookies, impersonate, proxy, timeout_s)

    fetcher = _RefreshingFetcher([(403, "no"), (200, "<html>retry</html>")])
    solver = _clearance_solver(web, fetcher)
    holder["s"] = solver

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    second = await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert second == ("<html>retry</html>", None)
    assert len(fetcher.calls) == 2
    assert web.requested_urls == ["https://www.javlibrary.com/a"]


@pytest.mark.asyncio
async def test_solver_clearance_breaker_disables_scope_after_repeated_quick_failures():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(403, "x")] * 3)
    solver = _clearance_solver(web, fetcher)

    with capture_logs() as logs:
        for name in "abcde":
            await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")

    assert len(fetcher.calls) == 3  # 第 3 次失败后熔断, d / e 不再直连
    assert len(web.requested_urls) == 5
    warnings = [log for log in logs if log["log_level"] == "warning" and "disabled" in log["event"]]
    assert len(warnings) == 1
    # 其他来源不受影响.
    await solver.get_page("https://www.javlibrary.com/z", scope="other")
    assert "other" in solver._clearances


@pytest.mark.asyncio
async def test_solver_clearance_breaker_reset_by_successful_reuse():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(403, "x"), (403, "x"), (200, "<html>ok</html>"), (403, "x"), (403, "x")])
    solver = _clearance_solver(web, fetcher)

    for name in "abcdefg":
        await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")

    assert "jl" not in solver._clearance_disabled  # 成功复用后计数清零, 复用过的记录再失效不算「刚记下」


@pytest.mark.asyncio
async def test_solver_clearance_unexpected_exception_logged_as_warning():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([ValueError("boom"), OSError("net")])
    solver = _clearance_solver(web, fetcher)

    with capture_logs() as logs:
        await solver.get_page("https://www.javlibrary.com/a", scope="jl")
        await solver.get_page("https://www.javlibrary.com/b", scope="jl")  # ValueError: warning
        await solver.get_page("https://www.javlibrary.com/c", scope="jl")  # OSError: info

    levels = [log["log_level"] for log in logs if "clearance reuse" in log["event"]]
    assert levels == ["warning", "info"]


@pytest.mark.asyncio
async def test_solver_clearance_direct_timeout_is_capped():
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>d</html>"), (200, "<html>d</html>")])
    solver = _clearance_solver(web, fetcher)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl", timeout=60000)
    await solver.get_page("https://www.javlibrary.com/b", scope="jl", timeout=60000)
    await solver.get_page("https://www.javlibrary.com/c", scope="jl", timeout=2000)

    assert fetcher.timeouts == [15.0, 2.0]


@pytest.mark.asyncio
async def test_solver_scope_queue_does_not_starve_other_scopes():
    """有会话的来源排队请求先等 scope 锁, 不各自占着全局信号量: 别的来源仍能拿到并发名额."""
    web = _SolverWeb(_solver_responder, gate_cmd="request.get")
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000, concurrency=2)  # type: ignore[arg-type]

    first = asyncio.create_task(solver.get_page("https://a.example/1", scope="site-a"))
    await asyncio.wait_for(web.gated.wait(), timeout=5)
    queued = [asyncio.create_task(solver.get_page(f"https://a.example/{i}", scope="site-a")) for i in (2, 3)]
    await asyncio.sleep(0.05)

    other = await asyncio.wait_for(
        solver.get_page("https://b.example/1", scope="site-b"), timeout=LOAD_TOLERANT_TIMEOUT
    )
    assert other == ("<html>https://b.example/1</html>", None)

    web.release.set()
    await asyncio.wait_for(asyncio.gather(first, *queued), timeout=5)


_SOLVER_ERR = {"status": "error", "message": "boom"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "permanent"),
    [(400, True), (404, True), (405, True), (501, True), (429, False), (500, False), (200, False)],
)
async def test_solver_session_refusal_permanence_by_status(status: int, permanent: bool):
    """不认会话命令的状态码永久不带会话; 会话满 / 一时出错只影响本次, 下次再试建会话."""
    responses: list[object] = [(status, _SOLVER_ERR), _SOLVER_OK]
    responses += [_SOLVER_OK] if permanent else [(status, _SOLVER_ERR), _SOLVER_OK]
    web = _FakeWeb(responses)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    first = await solver.get_page("https://a.example/1", scope="site-a")
    second = await solver.get_page("https://a.example/2", scope="site-a")

    assert first == second == ("<html>ok</html>", None)
    cmds = [call[2]["json"]["cmd"] for call in web.calls]
    if permanent:
        assert cmds == ["sessions.create", "request.get", "request.get"]
    else:
        assert cmds == ["sessions.create", "request.get", "sessions.create", "request.get"]


@pytest.mark.asyncio
async def test_solver_non_json_error_status_keeps_status_code():
    web = _FakeWeb([{"status": "ok"}, (502, ValueError("not json"))])
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None
    assert (failure.kind, failure.status, failure.message) == (FailureKind.HTTP_STATUS, 502, "HTTP 502")


@pytest.mark.asyncio
async def test_solver_non_json_ok_status_reports_not_json():
    web = _FakeWeb([{"status": "ok"}, (200, ValueError("not json"))])
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None and "not JSON" in failure.message


@pytest.mark.asyncio
async def test_solver_sessionless_fast_path_respects_close():
    web = _FakeWeb([(400, _SOLVER_ERR), _SOLVER_OK])
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]
    await solver.get_page("https://a.example/1", scope="site-a")
    await solver.close()

    html, failure = await solver.get_page("https://a.example/2", scope="site-a")

    assert html is None
    assert failure is not None and failure.message == "solver backend closed"


@pytest.mark.asyncio
async def test_solver_reads_error_envelope_on_http_error_status():
    """solver 的 4xx / 5xx 也是 JSON 信封: 请求时放行这些状态码, 由信封给出失败原因."""
    web = _FakeWeb([{"status": "ok"}, _SOLVER_BAD])
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None and failure.reason is FailureReason.CLOUDFLARE_CHALLENGE
    assert all(400 in call[2]["ok_statuses"] and 599 in call[2]["ok_statuses"] for call in web.calls)


class _FakeClock:
    """假时钟: sleep 只记录等待秒数, 不真等."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _limited_solver(
    fetcher: _FakeFetcher, clock: _FakeClock, acquired: list[str], **kwargs: Any
) -> tuple[SolverBackend, _SolverWeb]:
    web = _SolverWeb(_sessionless_clearance_handler)

    async def acquire(url: str) -> None:
        acquired.append(url)

    solver = _clearance_solver(web, fetcher, acquire=acquire, sleep=clock.sleep, **kwargs)
    return solver, web


@pytest.mark.asyncio
async def test_solver_clearance_reuse_does_not_double_acquire_for_prepaid_request():
    fetcher = _FakeFetcher([(200, "<html>d1</html>"), (200, "<html>d2</html>")])
    acquired: list[str] = []
    solver, _ = _limited_solver(fetcher, _FakeClock(), acquired)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")  # solver 自己不经 acquire
    await solver.get_page("https://www.javlibrary.com/b", scope="jl")
    await solver.get_page("https://www.javlibrary.com/c", scope="jl")

    # 调用方 (HttpClient._render) 已为每页取过一次许可, 直连的第一次不重复取; 单独驱动 solver 时因此没有 acquire.
    assert acquired == []


@pytest.mark.asyncio
async def test_pool_wires_solver_reuse_to_current_web_client_limiter():
    class _Web:
        def __init__(self) -> None:
            self.acquired: list[str] = []

        async def acquire(self, url: str) -> None:
            self.acquired.append(url)

    old, new = _Web(), _Web()
    pool = _make_pool(BrowserBackendName.SOLVER)
    pool._web = old  # type: ignore[assignment]
    solver = pool._create(BrowserBackendName.SOLVER)
    assert isinstance(solver, SolverBackend)
    assert solver._acquire is not None
    await solver._acquire("https://a.test/1")
    pool.rebind_web_client(new)  # type: ignore[arg-type]
    await solver._acquire("https://a.test/2")
    assert old.acquired == ["https://a.test/1"]
    assert new.acquired == ["https://a.test/2"]


@pytest.mark.asyncio
async def test_solver_clearance_429_keeps_clearance_and_retries_once():
    fetcher = _FakeFetcher([(429, "slow down", "7"), (200, "<html>d</html>")])
    clock = _FakeClock()
    acquired: list[str] = []
    solver, web = _limited_solver(fetcher, clock, acquired)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    result = await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert result == ("<html>d</html>", None)
    assert clock.sleeps == [7.0]
    assert len(fetcher.calls) == 2
    assert acquired == ["https://www.javlibrary.com/b"]  # 首次直连由调用方已付, 429 后的重试经限速器
    assert web.requested_urls == ["https://www.javlibrary.com/a"]  # 没打 solver
    assert "jl" in solver._clearances


@pytest.mark.asyncio
async def test_solver_clearance_429_does_not_trip_breaker():
    fetcher = _FakeFetcher([(429, "x"), (429, "x")] * 6)
    clock = _FakeClock()
    solver, web = _limited_solver(fetcher, clock, [])

    for name in "abcdefg":
        await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")

    assert "jl" not in solver._clearance_disabled
    assert solver._clearance_quick_failures.get("jl", 0) == 0
    assert "jl" in solver._clearances  # 一直没丢
    assert clock.sleeps == [5.0] * 6  # 没有 Retry-After 用默认 5 s
    # 每次 429 重试后仍失败才回退 solver, 且只重试一次 (每请求 2 次直连).
    assert len(fetcher.calls) == 12
    assert len(web.requested_urls) == 1 + 6


@pytest.mark.asyncio
async def test_solver_clearance_429_retry_only_once_then_falls_back():
    fetcher = _FakeFetcher([(429, "x", "1"), (429, "x", "1")])
    clock = _FakeClock()
    solver, _ = _limited_solver(fetcher, clock, [])

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    result = await solver.get_page("https://www.javlibrary.com/b", scope="jl")

    assert result == ("<html>https://www.javlibrary.com/b</html>", None)
    assert len(fetcher.calls) == 2
    assert clock.sleeps == [1.0]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, 5.0),
        ("", 5.0),
        ("3", 3.0),
        ("2.5", 2.5),
        ("999", 30.0),
        ("-4", 0.0),
        ("nan", 5.0),
        ("garbage", 5.0),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),  # 过去的日期
    ],
)
def test_parse_retry_after_clamps(header: str | None, expected: float):
    assert clearance_retry_after(header) == expected


def test_parse_retry_after_http_date_in_future_is_capped():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    soon = format_datetime(datetime.now(UTC) + timedelta(seconds=3600), usegmt=True)
    assert clearance_retry_after(soon) == 30.0


@pytest.mark.asyncio
async def test_solver_clearance_429_concurrent_requests_queue_through_limiter():
    """并发请求同时 429: 重试都经 acquire 排队 (这里用串行 acquire 模拟限速器), 不会超过每请求 2 次直连."""
    fetcher = _FakeFetcher([(429, "x", "1")] * 3 + [(200, "<html>ok</html>")] * 3)
    clock = _FakeClock()
    order: list[str] = []
    gate = asyncio.Lock()

    async def acquire(url: str) -> None:
        async with gate:
            order.append(url)
            await asyncio.sleep(0)

    web = _SolverWeb(_sessionless_clearance_handler)
    solver = _clearance_solver(web, fetcher, acquire=acquire, sleep=clock.sleep)
    await solver.get_page("https://www.javlibrary.com/seed", scope="jl")
    results = await asyncio.gather(*(solver.get_page(f"https://www.javlibrary.com/{n}", scope="jl") for n in "abc"))

    assert all(r[0] is not None for r in results)
    assert len(fetcher.calls) == 6
    assert len(order) == 3  # 每个请求只有 429 后的那次重试取许可
    assert web.requested_urls == ["https://www.javlibrary.com/seed"]


@pytest.mark.asyncio
async def test_solver_clearance_first_concurrent_batch_reuses_clearance_recorded_by_peer():
    """首批并发 (起初没有 clearance): 排队等信号量期间别人记下了 clearance, 拿到信号量后先试一次直连."""
    web = _SolverWeb(_sessionless_clearance_handler, delay=0.02)
    fetcher = _FakeFetcher([(200, "<html>d1</html>"), (200, "<html>d2</html>")])
    solver = _clearance_solver(web, fetcher, concurrency=1)

    results = await asyncio.gather(*(solver.get_page(f"https://www.javlibrary.com/{n}", scope="jl") for n in "abc"))

    assert all(r[0] is not None for r in results)
    assert len(web.requested_urls) == 1  # 只有第一个打了 solver, 其余排队后改走直连
    assert len(fetcher.calls) == 2


@pytest.mark.asyncio
async def test_solver_clearance_breaker_cools_down_then_retrips_on_one_failure():
    now = [1000.0]
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(403, "x")] * 3 + [(403, "x")] + [(200, "<html>ok</html>")])
    solver = _clearance_solver(web, fetcher, monotonic=lambda: now[0])

    for name in "abcde":
        await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")
    assert "jl" in solver._clearance_disabled
    assert len(fetcher.calls) == 3

    now[0] += 599
    await solver.get_page("https://www.javlibrary.com/f", scope="jl")
    assert len(fetcher.calls) == 3  # 冷却中仍不直连

    now[0] += 2  # 过了 10 分钟: 冷却结束, 先由 solver 重新记下 clearance, 之后的请求才直连探测
    await solver.get_page("https://www.javlibrary.com/g", scope="jl")
    assert "jl" not in solver._clearance_disabled
    assert len(fetcher.calls) == 3
    await solver.get_page("https://www.javlibrary.com/h", scope="jl")  # 探测失败 -> 立即重新熔断
    assert len(fetcher.calls) == 4
    assert "jl" in solver._clearance_disabled

    now[0] += 601
    await solver.get_page("https://www.javlibrary.com/i", scope="jl")  # solver 重新记下
    await solver.get_page("https://www.javlibrary.com/j", scope="jl")  # 探测成功
    assert len(fetcher.calls) == 5
    assert "jl" not in solver._clearance_disabled


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410, 500])
async def test_solver_clearance_non_challenge_status_keeps_clearance(status: int):
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(status, "nope"), (200, "<html>d</html>")])
    solver = _clearance_solver(web, fetcher)

    await solver.get_page("https://www.javlibrary.com/a", scope="jl")
    second = await solver.get_page("https://www.javlibrary.com/missing", scope="jl")
    third = await solver.get_page("https://www.javlibrary.com/c", scope="jl")

    assert second[0] == "<html>https://www.javlibrary.com/missing</html>"  # 该 URL 回退 solver
    assert third == ("<html>d</html>", None)  # clearance 没丢, 下一个仍直连
    assert solver._clearance_quick_failures.get("jl", 0) == 0
    assert web.requested_urls == ["https://www.javlibrary.com/a", "https://www.javlibrary.com/missing"]


class _LimiterWeb(_SolverWeb):
    """solver 通道 + 限速许可计数 (WebClient.acquire 的替身)."""

    def __init__(self, handler: Callable[[dict[str, Any]], object]) -> None:
        super().__init__(handler)
        self.acquired: list[str] = []

    async def acquire(self, url: str) -> None:
        self.acquired.append(url)


def _http_with_pool(monkeypatch: pytest.MonkeyPatch, fetcher: _FakeFetcher, web: _LimiterWeb):
    from amane.crawlers.http import HttpClient
    from amane.enums import BrowserMode

    monkeypatch.setattr("amane.net.browser._curl_clearance_fetch", fetcher)
    pool = BrowserPool(
        default_backends=[BrowserBackendName.SOLVER],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=web,  # type: ignore[arg-type]
        timeout_ms=1000,
        solver_reuse_clearance=True,
    )
    return HttpClient(web=web, browser=pool, browser_mode=BrowserMode.ALWAYS, browser_timeout=1000), pool  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_http_client_page_acquires_once_when_clearance_reused(monkeypatch: pytest.MonkeyPatch):
    """HttpClient + BrowserPool 接线: 每页只取一次许可; 复用直连成功时不再额外取."""
    web = _LimiterWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>direct</html>")])
    http, pool = _http_with_pool(monkeypatch, fetcher, web)

    await http.get_html("https://www.javlibrary.com/a")  # solver 过盾
    assert web.acquired == ["https://www.javlibrary.com/a"]
    web.acquired.clear()
    html = await http.get_html("https://www.javlibrary.com/b")  # 复用直连

    assert "direct" in html
    assert web.acquired == ["https://www.javlibrary.com/b"]
    await pool.close()


@pytest.mark.asyncio
async def test_http_client_page_acquires_twice_when_reuse_hits_429_then_retries(monkeypatch: pytest.MonkeyPatch):
    web = _LimiterWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(429, "x", "0"), (200, "<html>direct</html>")])
    http, pool = _http_with_pool(monkeypatch, fetcher, web)
    monkeypatch.setattr("amane.net.browser.asyncio.sleep", _no_sleep, raising=False)

    await http.get_html("https://www.javlibrary.com/a")
    web.acquired.clear()
    await http.get_html("https://www.javlibrary.com/b")

    assert web.acquired == ["https://www.javlibrary.com/b"] * 2  # _render 一次 + 429 重试一次
    await pool.close()


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_solver_clearance_second_reuse_inside_semaphore_does_not_wait_on_429():
    """持有全局信号量时的第二次复用遇 429: 不睡 Retry-After, 直接走 solver; 且这次额外请求自己取许可."""
    clock = _FakeClock()
    acquired: list[str] = []
    web = _SolverWeb(_sessionless_clearance_handler, delay=0.02)
    fetcher = _FakeFetcher([(429, "x", "20")])

    async def acquire(url: str) -> None:
        acquired.append(url)

    solver = _clearance_solver(web, fetcher, acquire=acquire, sleep=clock.sleep, concurrency=1)
    results = await asyncio.gather(*(solver.get_page(f"https://www.javlibrary.com/{n}", scope="jl") for n in "ab"))

    assert all(r[0] is not None for r in results)
    assert clock.sleeps == []
    assert acquired == ["https://www.javlibrary.com/b"]  # 第二次复用的额外请求


@pytest.mark.asyncio
async def test_solver_clearance_concurrent_failures_count_breaker_once():
    """同一条 clearance 被并发请求同时判失效: 只有真正作废它的第一个计入熔断."""
    web = _SolverWeb(_sessionless_clearance_handler)
    solver = _clearance_solver(web, _FakeFetcher([]))
    await solver.get_page("https://www.javlibrary.com/seed", scope="jl")
    clearance = solver._clearances["jl"]

    for _ in range(5):  # 五个并发请求先后对同一条记录报失效
        solver._drop_clearance("jl", clearance, "status 403")

    assert solver._clearance_quick_failures.get("jl") == 1
    assert "jl" not in solver._clearance_disabled


# 站点代理: 本地引擎按来源 context 设置, solver 写入请求体与建会话命令, 池逐请求透传.


@pytest.mark.parametrize(
    ("proxy", "playwright", "solver"),
    [
        ("http://127.0.0.1:1083", {"server": "http://127.0.0.1:1083"}, {"url": "http://127.0.0.1:1083"}),
        (
            "socks5://u%40x:p%3Aw@10.0.0.1:1080",
            {"server": "socks5://10.0.0.1:1080", "username": "u@x", "password": "p:w"},
            {"url": "socks5://10.0.0.1:1080", "username": "u@x", "password": "p:w"},
        ),
    ],
    ids=["plain", "credentials"],
)
def test_proxy_option_formats(proxy: str, playwright: dict[str, str], solver: dict[str, str]):
    assert playwright_proxy(proxy) == playwright
    assert solver_proxy(proxy) == solver


@pytest.mark.asyncio
async def test_pool_forwards_site_proxy_to_backend():
    pool = _make_pool(_P)
    backend = _RecordingBackend()
    pool._instances[_P] = backend
    await pool.get_page("https://a.example/", scope="a", proxy="http://127.0.0.1:1")
    await pool.get_page("https://a.example/", scope="a")
    assert [call[1]["proxy"] for call in backend.calls] == ["http://127.0.0.1:1", None]


@pytest.mark.asyncio
async def test_local_backend_creates_context_with_site_proxy_and_rebuilds_on_change():
    page = _FakePage(["<html>ok</html>"])
    backend = _FakeLocalBackend(page)

    await backend.get_page("https://a.example/1", scope="a", proxy="http://p1:1")
    await backend.get_page("https://a.example/2", scope="a", proxy="http://p1:1")
    await backend.get_page("https://a.example/3", scope="a", proxy="http://p2:2")
    await backend.get_page("https://b.example/1", scope="b")

    contexts = backend.browser.contexts
    assert [c.proxy for c in contexts] == [{"server": "http://p1:1"}, {"server": "http://p2:2"}, None]
    assert [c.closed for c in contexts] == [True, False, False]


@pytest.mark.asyncio
async def test_solver_sends_site_proxy_in_session_and_request():
    solver, web = _make_solver([{"status": "ok"}, _SOLVER_OK])

    await solver.get_page("https://a.example/", scope="site-a", proxy="http://u:p@127.0.0.1:9")

    expected = {"url": "http://127.0.0.1:9", "username": "u", "password": "p"}
    assert [(c[2]["json"]["cmd"], c[2]["json"].get("proxy")) for c in web.calls] == [
        ("sessions.create", expected),
        ("request.get", expected),
    ]


@pytest.mark.asyncio
async def test_solver_without_site_proxy_sends_none_and_recreates_session_when_proxy_changes():
    solver, web = _make_solver([{"status": "ok"}, _SOLVER_OK, {"status": "ok"}, {"status": "ok"}, _SOLVER_OK])

    await solver.get_page("https://a.example/1", scope="site-a")
    await solver.get_page("https://a.example/2", scope="site-a", proxy="http://127.0.0.1:9")

    assert [(c[2]["json"]["cmd"], "proxy" in c[2]["json"]) for c in web.calls] == [
        ("sessions.create", False),
        ("request.get", False),
        ("sessions.destroy", False),
        ("sessions.create", True),
        ("request.get", True),
    ]


# (fork) solver 前的等待 (scope 锁 / 全局信号量) 记入 QueueClock, 不计入第三段取回时限.


def _queued_get(solver: SolverBackend, clock: QueueClock, url: str, scope: str) -> asyncio.Task:
    with bind_queue_clock(clock):
        return asyncio.create_task(solver.get_page(url, scope=scope))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope_b", "concurrency"),
    [("site-a", 4), ("site-b", 1)],
    ids=["scope_lock", "global_semaphore"],
)
async def test_solver_queue_wait_is_recorded_in_the_queue_clock(scope_b: str, concurrency: int):
    web = _SolverWeb(_solver_responder, gate_cmd="request.get")
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        concurrency=concurrency,
    )
    first = asyncio.create_task(solver.get_page("https://a.example/1", scope="site-a"))
    await asyncio.wait_for(web.gated.wait(), 5)  # 第一个请求占着锁 / 名额
    clock = QueueClock()
    second = _queued_get(solver, clock, "https://b.example/2", scope_b)
    await asyncio.sleep(0.05)
    assert clock.queueing  # 第二个请求在等锁 / 信号量, 记为排队中
    web.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert not clock.queueing
    assert clock.waited() >= 0.04


@pytest.mark.asyncio
async def test_solver_without_queue_clock_just_runs():
    web = _SolverWeb(_solver_responder)
    solver = SolverBackend(web_provider=lambda: web, url="http://solver.test:8191", default_timeout=1000)  # type: ignore[arg-type]
    assert await solver.get_page("https://a.example/1", scope="site-a") == ("<html>https://a.example/1</html>", None)


def _pause_remaining(pool: BrowserPool, scope: str) -> float:
    state = pool._pause_states.get(scope)
    return max(0.0, state.until - browser_module.time.monotonic()) if state is not None else 0.0


def _paused_pool(
    monkeypatch: pytest.MonkeyPatch,
    backend: _ScriptedBackend,
    *,
    threshold: int = 3,
    start_s: float = 60.0,
    max_s: float = 3600.0,
) -> BrowserPool:
    pool = BrowserPool(
        default_backends=[_P],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=_FakeWeb([]),  # type: ignore[arg-type]
        timeout_ms=1000,
        failure_pause_threshold=threshold,
        failure_pause_s=start_s,
        failure_pause_max_s=max_s,
    )
    _install(monkeypatch, pool, {_P: backend})
    return pool


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_s", "max_s", "expected"),
    [(60.0, 300.0, [60.0, 120.0, 240.0, 300.0, 300.0]), (600.0, 300.0, [600.0] * 5)],
    ids=["capped", "start_above_cap"],
)
async def test_pool_pause_cap_is_a_setting(
    monkeypatch: pytest.MonkeyPatch, start_s: float, max_s: float, expected: list[float]
):
    """翻倍到上限为止; 起始暂停比上限还大时一直按起始值."""
    now = [1000.0]
    monkeypatch.setattr("amane.net.browser.time", types.SimpleNamespace(monotonic=lambda: now[0]))
    pool = _paused_pool(monkeypatch, _ScriptedBackend([(None, _TIMEOUT)]), threshold=1, start_s=start_s, max_s=max_s)
    seen: list[float | None] = []
    for _ in expected:
        await pool.get_page("https://a.example/", scope="a")
        seen.append(_pause_remaining(pool, "a"))
        now[0] += 3601
    assert seen == expected


@pytest.mark.asyncio
async def test_pool_pauses_scope_after_consecutive_failures_and_probes_after_expiry(monkeypatch: pytest.MonkeyPatch):
    """Q229: 连续失败满阈值后暂停该来源 (不再调用后端, 返回挑战未解决); 到期放一个请求试探, 通了解除."""
    now = [1000.0]
    monkeypatch.setattr(
        "amane.net.browser.time", types.SimpleNamespace(monotonic=lambda: now[0])
    )  # 只替换本模块的时钟, 不动事件循环的
    backend = _ScriptedBackend([(None, _TIMEOUT)])
    pool = _paused_pool(monkeypatch, backend)

    for _ in range(3):
        assert await pool.get_page("https://a.example/", scope="a") == (None, _TIMEOUT)
    assert backend.calls == 3
    assert _pause_remaining(pool, "a") == 60.0

    html, failure = await pool.get_page("https://a.example/", scope="a")  # 暂停中: 不调用后端
    assert html is None
    assert failure is not None
    assert failure.reason is FailureReason.CLOUDFLARE_CHALLENGE
    assert backend.calls == 3
    assert await pool.get_page("https://b.example/", scope="b") == (None, _TIMEOUT)  # 别的来源不受影响
    assert backend.calls == 4

    now[0] += 61
    backend._results = [("<html>ok</html>", None)]
    assert await pool.get_page("https://a.example/", scope="a") == ("<html>ok</html>", None)  # 试探通了
    assert _pause_remaining(pool, "a") == 0.0
    assert await pool.get_page("https://a.example/", scope="a") == ("<html>ok</html>", None)


@pytest.mark.asyncio
async def test_pool_pause_doubles_when_probe_fails_and_zero_disables(monkeypatch: pytest.MonkeyPatch):
    now = [1000.0]
    monkeypatch.setattr(
        "amane.net.browser.time", types.SimpleNamespace(monotonic=lambda: now[0])
    )  # 只替换本模块的时钟, 不动事件循环的
    backend = _ScriptedBackend([(None, _TIMEOUT)])
    pool = _paused_pool(monkeypatch, backend, threshold=2)
    for _ in range(2):
        await pool.get_page("https://a.example/", scope="a")
    now[0] += 61
    await pool.get_page("https://a.example/", scope="a")  # 试探失败
    assert backend.calls == 3
    assert _pause_remaining(pool, "a") == 120.0  # 翻倍
    for _ in range(8):  # 按时长封顶 1 小时, 不按倍数
        now[0] += 3601
        await pool.get_page("https://a.example/", scope="a")
    assert _pause_remaining(pool, "a") == 3600.0

    off = _paused_pool(monkeypatch, backend, threshold=0)
    before = backend.calls
    for _ in range(5):
        await off.get_page("https://a.example/", scope="a")
    assert backend.calls == before + 5  # 关闭时不暂停


class _HangingBackend:
    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def get_page(self, url: str, **kwargs: Any) -> BrowserPageResult:
        self.entered.set()
        await asyncio.sleep(60)
        return "<html>late</html>", None

    async def close(self) -> None:
        pass


async def _time_out_once_hanging(pool: BrowserPool, hanging: _HangingBackend) -> None:
    """外层时限在挂住的后端已经开始之后才到期 (固定时限在忙机器上会赶在前一个后端失败之前)."""
    hanging.entered.clear()
    with pytest.raises(asyncio.TimeoutError):
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT) as deadline:
            call = asyncio.create_task(pool.get_page("https://a.example/", scope="a"))
            try:
                await hanging.entered.wait()
                deadline.reschedule(asyncio.get_running_loop().time())
                await call
            finally:
                call.cancel()
                await asyncio.wait({call})


@pytest.mark.asyncio
async def test_pool_counts_outer_cancellation_after_a_backend_failed_toward_pause(monkeypatch: pytest.MonkeyPatch):
    """Q229: 兜底阶段的外层时限取消取页 (第一个后端失败、第二个挂住): 这种取消算一次失败, 凑够阈值进入暂停;
    链里还没有后端失败的取消不算."""
    now = [1000.0]
    monkeypatch.setattr(
        "amane.net.browser.time", types.SimpleNamespace(monotonic=lambda: now[0])
    )  # 只替换本模块的时钟, 不动事件循环的
    pool = BrowserPool(
        default_backends=[_P, _C],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=_FakeWeb([]),  # type: ignore[arg-type]
        timeout_ms=1000,
        failure_pause_threshold=2,
        failure_pause_s=60.0,
    )
    hanging = _HangingBackend()
    _install(monkeypatch, pool, {_P: _ScriptedBackend([(None, _TIMEOUT)]), _C: hanging})

    for _ in range(2):
        await _time_out_once_hanging(pool, hanging)
    assert pool.paused("a")

    hang_first = BrowserPool(
        default_backends=[_C],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=_FakeWeb([]),  # type: ignore[arg-type]
        timeout_ms=1000,
        failure_pause_threshold=1,
        failure_pause_s=60.0,
    )
    hanging = _HangingBackend()
    _install(monkeypatch, hang_first, {_C: hanging})
    await _time_out_once_hanging(hang_first, hanging)
    assert not hang_first.paused("a")


@pytest.mark.asyncio
async def test_pause_message_is_fixed_and_bypass_skips_the_pause(monkeypatch: pytest.MonkeyPatch):
    from amane.net.challenge import pause_bypass
    from amane.net.errors import BROWSER_PAUSED_DETAIL

    backend = _ScriptedBackend([(None, _TIMEOUT)])
    pool = _paused_pool(monkeypatch, backend, threshold=1)
    await pool.get_page("https://a.example/", scope="a")
    html, failure = await pool.get_page("https://a.example/", scope="a")
    assert html is None and failure is not None and failure.message == BROWSER_PAUSED_DETAIL
    assert backend.calls == 1

    token = pause_bypass.set(True)
    try:
        assert not pool.paused("a")
        await pool.get_page("https://a.example/", scope="a")  # 用户主动检查: 照常发请求
    finally:
        pause_bypass.reset(token)
    assert backend.calls == 2
    assert pool.paused("a")  # 绕过的请求不改变暂停状态


@pytest.mark.asyncio
async def test_successful_user_check_clears_the_pause_but_a_failed_one_does_not_count(monkeypatch: pytest.MonkeyPatch):
    """Q229 复审 5: 用户主动检测 (pause_bypass) 失败不计数、不改暂停; 成功说明来源通了, 解除暂停."""
    from amane.net.challenge import pause_bypass

    backend = _ScriptedBackend([(None, _TIMEOUT)])
    pool = _paused_pool(monkeypatch, backend, threshold=1)
    await pool.get_page("https://a.example/", scope="a")
    assert pool.paused("a")
    token = pause_bypass.set(True)
    try:
        await pool.get_page("https://a.example/", scope="a")  # 检测失败: 仍暂停
        assert _pause_remaining(pool, "a") > 0
        backend._results = [("<html>ok</html>", None)]
        assert await pool.get_page("https://a.example/", scope="a") == ("<html>ok</html>", None)
    finally:
        pause_bypass.reset(token)
    assert not pool.paused("a")
    assert _pause_remaining(pool, "a") == 0.0


@pytest.mark.asyncio
async def test_solver_age_gate_page_is_refetched_directly_with_cookies():
    """solver 的 request.get 不转发 cookie: 带年龄确认 cookie 的站第一次经 solver 拿到确认页时, 用刚记下的 clearance 带 cookie 直连重取 (minnano 的 age_verification)."""
    age_page = "<html><body><div>年齢認証</div><p>あなたは18歳以上ですか?</p></body></html>"

    def handler(payload: dict[str, Any]) -> object:
        if payload["cmd"] == "sessions.create":
            return (400, {"status": "error", "message": "unsupported"})
        data = _clearance_ok(payload["url"])
        data["solution"]["response"] = age_page  # type: ignore[index]
        data["solution"]["cookies"] = [{"name": "cf_clearance", "value": "abc", "domain": ".minnano-av.com"}]  # type: ignore[index]
        return data

    web = _SolverWeb(handler)
    fetcher = _FakeFetcher([(200, "<html>real page</html>")])
    solver = _clearance_solver(web, fetcher)
    page = await solver.get_page(
        "https://www.minnano-av.com/search_result.php", scope="minnano", cookies={"age_verified": "1"}
    )
    assert page == ("<html>real page</html>", None)
    assert fetcher.calls[0][2]["age_verified"] == "1"
    # 没带 cookie 的请求不重取: 确认页照原样交回
    web2 = _SolverWeb(handler)
    fetcher2 = _FakeFetcher([])
    plain = await _clearance_solver(web2, fetcher2).get_page("https://www.minnano-av.com/x", scope="minnano")
    assert plain[0] == age_page and fetcher2.calls == []


@pytest.mark.asyncio
async def test_solver_clearance_expired_by_age_does_not_trip_breaker():
    """(fork) 每次拿到后放 30 分钟才用 (定时登录检查): 过期不计熔断; 刚拿到就被拒的照旧计."""
    now = [1000.0]
    web = _SolverWeb(_sessionless_clearance_handler)
    fetcher = _FakeFetcher([(403, "x")] * 8)
    solver = _clearance_solver(web, fetcher, monotonic=lambda: now[0])

    for name in "abcde":
        await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")
        now[0] += 30 * 60
    assert len(fetcher.calls) == 4  # 每次都重新拿、重新试
    assert "jl" not in solver._clearance_disabled

    for name in "fghi":
        await solver.get_page(f"https://www.javlibrary.com/{name}", scope="jl")
    assert "jl" in solver._clearance_disabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (429, "slow down", FailureReason.RATE_LIMITED),
        (503, "oops", FailureReason.SERVER_ERROR),
        (403, "<script>window._cf_chl_opt={}</script>", FailureReason.CLOUDFLARE_CHALLENGE),
        (403, "denied", FailureReason.HTTP_ERROR),
    ],
)
async def test_solver_reports_site_error_statuses_as_failures(status: int, body: str, reason: FailureReason):
    solver, _ = _make_solver([{"status": "ok"}, {"status": "ok", "solution": {"response": body, "status": status}}])

    html, failure = await solver.get_page("https://a.example/", scope="site-a")

    assert html is None
    assert failure is not None and failure.status == status
    assert classify_request_error(failure) is reason


# (fork) ``solver_only`` 来源: 只走 solver. 现在没有来源声明它, 用改了声明的 xslist 测这套机制.


def _force_solver_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.crawlers.actor.sites.xslist import XsListActorCrawler

    profile = dataclasses.replace(XsListActorCrawler.profile(), solver_only=True)
    monkeypatch.setattr(XsListActorCrawler, "profile", classmethod(lambda cls: profile))


def _solver_only_setup(
    monkeypatch: pytest.MonkeyPatch, solver: _ScriptedBackend, **xslist: Any
) -> tuple[Any, _ScriptedBackend]:
    """全局后端列表 ``[solver, patchright]`` 下的爬虫工厂; 返回 (工厂, 本机引擎替身)."""
    from amane.config import SiteConfig
    from amane.crawlers.factory import CrawlerFactory
    from amane.crawlers.http import HttpClient

    web = _LimiterWeb(_sessionless_clearance_handler)
    pool = BrowserPool(
        default_backends=[_S, _P],
        solver_url="http://solver.test:8191",
        proxy=None,
        web_client=web,  # type: ignore[arg-type]
        timeout_ms=1000,
    )
    engine = _ScriptedBackend([("<html>engine</html>", None)])
    _install(monkeypatch, pool, {_S: solver, _P: engine})
    _force_solver_only(monkeypatch)
    configs = {"javlibrary": SiteConfig()}
    if xslist:
        configs["xslist"] = SiteConfig(**xslist)
    return CrawlerFactory(HttpClient(web=web, browser=pool), configs), engine  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("xslist", [{}, {"browser_backend": [_P]}], ids=["没有站点配置", "站点设成本机引擎"])
async def test_solver_only_source_never_uses_local_engines(
    monkeypatch: pytest.MonkeyPatch, xslist: dict[str, Any]
) -> None:
    solver = _ScriptedBackend([(None, _TIMEOUT)])
    factory, engine = _solver_only_setup(monkeypatch, solver, **xslist)
    crawler = await factory.get_actor("xslist")

    with pytest.raises(RequestError):
        await crawler.client.get_html("https://xslist.org/en/model/1.html")
    assert (solver.calls, engine.calls) == (1, 0)

    # javlibrary 照常按全局顺序换下一个后端
    javlibrary = await factory.get("javlibrary")
    assert await javlibrary.client.get_html("https://www.javlibrary.com/a") == "<html>engine</html>"
    assert (solver.calls, engine.calls) == (2, 1)


@pytest.mark.asyncio
async def test_solver_only_source_with_browser_off_does_not_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.enums import BrowserMode
    from amane.net.errors import SourceError

    solver = _ScriptedBackend([("<html>ok</html>", None)])
    factory, engine = _solver_only_setup(monkeypatch, solver, use_browser=BrowserMode.OFF)
    crawler = await factory.get_actor("xslist")

    with pytest.raises(SourceError) as caught:
        await crawler.client.get_html("https://xslist.org/en/model/1.html")
    assert caught.value.reason is FailureReason.CRAWLER_UNAVAILABLE
    assert (solver.calls, engine.calls) == (0, 0)


class _SpacingClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _scripted_solver(pages: list[object], clock: _SpacingClock, **kwargs: Any) -> tuple[SolverBackend, _SolverWeb]:
    """会话命令一律 ok, 页面请求按顺序给 ``pages``."""

    def handler(payload: dict[str, Any]) -> object:
        return {"status": "ok"} if payload["cmd"].startswith("sessions.") else pages.pop(0)

    web = _SolverWeb(handler)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        sleep=clock.sleep,
        monotonic=clock,
        fresh_session_scopes=fresh_session_scopes(),
        **kwargs,
    )
    return solver, web


def _site_answer(status: int, body: str = "<html>nothing here</html>") -> dict[str, Any]:
    return {"status": "ok", "solution": {"response": body, "status": status}}


@pytest.mark.parametrize(
    "bad",
    [
        {"status": "error", "message": "challenge-persisted"},
        {"status": "error", "message": "page returned empty content"},
        _site_answer(200, ""),
        _site_answer(403),
    ],
    ids=["challenge", "empty-error", "empty-page", "403"],
)
@pytest.mark.asyncio
async def test_solver_fresh_session_after_failure_and_spaced_retry(bad: dict[str, Any]) -> None:
    clock = _SpacingClock()
    solver, web = _scripted_solver([bad, _SOLVER_OK, _SOLVER_OK], clock)

    await solver.get_page("https://xslist.org/1", scope="xslist")
    clock.now += 5
    await solver.get_page("https://xslist.org/2", scope="xslist")
    await solver.get_page("https://xslist.org/3", scope="xslist")

    assert [call["cmd"] for call in web.calls] == [
        "sessions.create",
        "request.get",
        "sessions.destroy",
        "sessions.create",
        "request.get",
        "request.get",  # 成功后会话照常复用
    ]
    names = [call["session"] for call in web.calls]
    assert names[:3] == ["xslist"] * 3
    assert names[3] != "xslist"
    assert names[3:] == [names[3]] * 3
    assert clock.sleeps == [15.0]  # 只有失败之后等, 成功之后不等


@pytest.mark.parametrize("status", [404, 429, 500])
@pytest.mark.asyncio
async def test_solver_fresh_session_kept_on_site_answers(status: int) -> None:
    clock = _SpacingClock()
    solver, web = _scripted_solver([_site_answer(status), _SOLVER_OK], clock)

    await solver.get_page("https://xslist.org/1", scope="xslist")
    await solver.get_page("https://xslist.org/2", scope="xslist")

    assert [call["cmd"] for call in web.calls].count("sessions.destroy") == 0


@pytest.mark.asyncio
async def test_solver_javlibrary_keeps_session_and_does_not_wait() -> None:
    assert fresh_session_scopes() == {"xslist", "avwikidb"}
    clock = _SpacingClock()
    solver, web = _scripted_solver([_SOLVER_BAD, _SOLVER_BAD, _SOLVER_OK], clock)

    for i in range(3):
        await solver.get_page(f"https://www.javlibrary.com/{i}", scope="javlibrary")

    assert [call["cmd"] for call in web.calls] == ["sessions.create", *["request.get"] * 3]
    assert clock.sleeps == []


@pytest.mark.asyncio
async def test_solver_spacing_wait_does_not_hold_the_global_slot() -> None:
    clock = _SpacingClock()
    release = asyncio.Event()
    waiting = asyncio.Event()

    async def blocked_sleep(seconds: float) -> None:
        waiting.set()
        await release.wait()

    solver, _ = _scripted_solver([_SOLVER_BAD, _SOLVER_OK, _SOLVER_OK], clock, concurrency=1)
    solver._sleep = blocked_sleep
    await solver.get_page("https://xslist.org/1", scope="xslist")
    retry = asyncio.create_task(solver.get_page("https://xslist.org/2", scope="xslist"))
    await asyncio.wait_for(waiting.wait(), 5)

    other = await asyncio.wait_for(solver.get_page("https://b.example/1", scope="site-b"), 5)

    assert other == ("<html>ok</html>", None)
    release.set()
    assert await asyncio.wait_for(retry, 5) == ("<html>ok</html>", None)


@pytest.mark.parametrize(
    "broken",
    [
        TimeoutError("boom"),
        asyncio.CancelledError(),
        (500, {"status": "error", "message": "Error: browser is stuck"}),
    ],
    ids=["timeout", "cancelled", "error-answer"],
)
@pytest.mark.asyncio
async def test_solver_failed_destroy_uses_new_name_and_retries_on_close(broken: object) -> None:
    clock = _SpacingClock()
    destroyed: list[str] = []
    pages: list[object] = [_SOLVER_BAD, _SOLVER_OK]
    healthy = False

    def handler(payload: dict[str, Any]) -> object:
        if payload["cmd"] == "request.get":
            return pages.pop(0)
        if payload["cmd"] == "sessions.destroy":
            destroyed.append(payload["session"])
            if not healthy:
                if isinstance(broken, BaseException):
                    raise broken
                return broken
        return {"status": "ok"}

    web = _SolverWeb(handler)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        sleep=clock.sleep,
        monotonic=clock,
        fresh_session_scopes=fresh_session_scopes(),
    )

    if isinstance(broken, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await solver.get_page("https://xslist.org/1", scope="xslist")
    else:
        with capture_logs() as logs:
            await solver.get_page("https://xslist.org/1", scope="xslist")
        assert [e["session"] for e in logs if e["event"] == "solver session destroy failed"] == ["xslist"]
    assert await solver.get_page("https://xslist.org/2", scope="xslist") == ("<html>ok</html>", None)

    new_name = web.calls[-1]["session"]
    assert new_name != "xslist"
    healthy = True
    destroyed.clear()
    await solver.close()
    assert sorted(destroyed) == sorted(["xslist", new_name])


@pytest.mark.asyncio
async def test_solver_destroy_of_missing_session_is_not_retried() -> None:
    clock = _SpacingClock()
    pages: list[object] = [_SOLVER_BAD]

    def handler(payload: dict[str, Any]) -> object:
        if payload["cmd"] == "request.get":
            return pages.pop(0)
        if payload["cmd"] == "sessions.destroy":
            return 500, {"status": "error", "message": "Error: The session doesn't exist."}
        return {"status": "ok"}

    web = _SolverWeb(handler)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        sleep=clock.sleep,
        monotonic=clock,
        fresh_session_scopes=fresh_session_scopes(),
    )

    await solver.get_page("https://xslist.org/1", scope="xslist")
    await solver.close()

    assert [call["cmd"] for call in web.calls].count("sessions.destroy") == 1


@pytest.mark.asyncio
async def test_solver_queued_request_with_new_clearance_does_not_wait() -> None:
    clock = _SpacingClock()
    solution = {
        "response": "<html>ok</html>",
        "status": 200,
        "userAgent": "Firefox",
        "cookies": [{"name": "cf_clearance", "value": "abc", "domain": ".xslist.org"}],
    }

    async def fetcher(*args: object) -> tuple[int, str]:
        return 200, "<html>direct</html>"

    solver, web = _scripted_solver([], clock, reuse_clearance=True, clearance_fetcher=fetcher)
    solver._solver_failed_at["xslist"] = clock()
    lock = solver._lock_for("xslist")
    await lock.acquire()
    queued = asyncio.create_task(solver.get_page("https://xslist.org/2", scope="xslist"))
    await asyncio.sleep(0)
    solver._record_clearance("https://xslist.org/1", "xslist", solution)
    lock.release()

    assert await asyncio.wait_for(queued, 5) == ("<html>direct</html>", None)
    assert clock.sleeps == []
    assert web.calls == []


def _warmup_solver(pages: list[object], direct: list[str]) -> tuple[SolverBackend, _SolverWeb]:
    async def fetcher(url: str, *args: object) -> tuple[int, str]:
        direct.append(url)
        return 200, "No results found."

    return _scripted_solver(
        pages, _SpacingClock(), reuse_clearance=True, clearance_fetcher=fetcher, warmup_urls=solver_warmup_urls()
    )


def _page_urls(web: _SolverWeb) -> list[str]:
    return [call["url"] for call in web.calls if call["cmd"] == "request.get"]


@pytest.mark.asyncio
async def test_solver_warmup_then_direct_fetch() -> None:
    home = {
        "status": "ok",
        "solution": {
            "response": "<html>home</html>",
            "status": 200,
            "userAgent": "Firefox",
            "cookies": [{"name": "cf_clearance", "value": "abc", "domain": ".xslist.org"}],
        },
    }
    direct: list[str] = []
    solver, web = _warmup_solver([home], direct)
    search = "https://xslist.org/search?query=nobody&lg=en"

    assert await solver.get_page(search, scope="xslist") == ("No results found.", None)
    assert _page_urls(web) == [solver_warmup_urls()["xslist"]]
    assert direct == [search]


@pytest.mark.asyncio
async def test_solver_warmup_failure_does_not_send_the_page() -> None:
    direct: list[str] = []
    solver, web = _warmup_solver([_SOLVER_BAD], direct)

    html, failure = await solver.get_page("https://xslist.org/en/model/1.html", scope="xslist")

    assert html is None
    assert failure is not None
    assert _page_urls(web) == [solver_warmup_urls()["xslist"]]
    assert direct == []


@pytest.mark.asyncio
async def test_solver_javlibrary_has_no_warmup() -> None:
    assert set(solver_warmup_urls()) == {"xslist"}
    direct: list[str] = []
    solver, web = _warmup_solver([_SOLVER_OK], direct)

    await solver.get_page("https://www.javlibrary.com/1", scope="javlibrary")

    assert _page_urls(web) == ["https://www.javlibrary.com/1"]


# (fork) 远端 solver 够不着本机回环代理: 声明了的来源不传给它, 别的来源照旧.


@pytest.mark.parametrize(
    ("scope", "solver_url", "proxy", "sent"),
    [
        ("site-a", "http://solver.test:8191", "http://127.0.0.1:1080", None),
        ("site-a", "http://solver.test:8191", "http://localhost:1080", None),
        ("site-a", "http://127.0.0.1:8191", "http://127.0.0.1:1080", "http://127.0.0.1:1080"),
        ("site-a", "http://solver.test:8191", "http://proxy.test:1080", "http://proxy.test:1080"),
        ("site-b", "http://solver.test:8191", "http://127.0.0.1:1080", "http://127.0.0.1:1080"),
    ],
)
@pytest.mark.asyncio
async def test_solver_loopback_proxy_skipped_only_for_declared_scopes(
    scope: str, solver_url: str, proxy: str, sent: str | None
):
    web = _SolverWeb(_solver_responder)
    solver = SolverBackend(
        web_provider=lambda: web,  # type: ignore[arg-type]
        url=solver_url,
        default_timeout=1000,
        loopback_proxy_skip_scopes=frozenset({"site-a"}),
    )

    await solver.get_page("https://a.example/1", scope=scope, proxy=proxy)

    (create,) = [call for call in web.calls if call["cmd"] == "sessions.create"]
    assert create.get("proxy", {}).get("url") == sent


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:8191", True),
        ("LOCALHOST:8191", True),
        ("http://127.0.0.1:8191", True),
        ("socks5://127.8.0.3:1080", True),
        ("http://[::1]:8191", True),
        ("http://127.example.com:8191", False),
        ("http://127.0.0.1.example.com", False),
        ("http://0.0.0.0:8191", False),
        ("http://solver.test:8191", False),
        ("", False),
    ],
)
def test_loopback_means_this_machine_only(url: str, expected: bool):
    assert _is_loopback(url) is expected


@pytest.mark.asyncio
async def test_solver_warmup_and_page_take_separate_permits() -> None:
    """(fork) Q372: 没有过盾记录时 warmup 页与目标页各占一个限速许可, 不在一次许可里连发."""
    home = {
        "status": "ok",
        "solution": {
            "response": "<html>home</html>",
            "status": 200,
            "userAgent": "Firefox",
            "cookies": [{"name": "cf_clearance", "value": "abc", "domain": ".xslist.org"}],
        },
    }
    sent: list[str] = []

    async def acquire(url: str) -> None:
        sent.append("permit")

    async def fetcher(url: str, *args: object) -> tuple[int, str]:
        sent.append("direct")
        return 200, "No results found."

    solver, _ = _scripted_solver(
        [home],
        _SpacingClock(),
        reuse_clearance=True,
        clearance_fetcher=fetcher,
        warmup_urls=solver_warmup_urls(),
        acquire=acquire,
    )

    await solver.get_page("https://xslist.org/search?query=x&lg=en", scope="xslist")

    # warmup 算在调用方已取的许可上; 直连目标页之前另取一个
    assert sent == ["permit", "direct"]
