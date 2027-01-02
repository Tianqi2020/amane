"""(fork) 质询后面的图片下载带过盾记录、与取页面同一路 (``net/clearance_gate.py``). 假 solver、假应答, cookie 与代理全是假的."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from curl_cffi.requests.errors import RequestsError

from amane.app.runtime import build_network_stack
from amane.config import HotSettings
from amane.crawlers import solver_gate
from amane.crawlers.http import HttpClient
from amane.crawlers.solver_gate import SolverClearanceGate
from amane.enums import BrowserBackendName
from amane.net.browser import SolverBackend
from amane.net.clearance_gate import DirectAccess
from amane.net.corner_window import CornerWindowBackend
from amane.net.errors import (
    BROWSER_PAUSED_DETAIL,
    FailureKind,
    FailureReason,
    RequestError,
    RequestFailure,
    SourceError,
)
from amane.net.proxy_pool import _cooling_error
from amane.net.recording import last_exit, note_exit
from amane.net.site_session import BUDGET_EXHAUSTED_DETAIL
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

if TYPE_CHECKING:
    from pathlib import Path

    from amane.app.runtime import NetworkStack
    from amane.media.resource_store import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")

IMAGE = "https://xslist.org/kojav/model2/0/1.jpg"
WARMUP = "https://xslist.org/zh"
SOLVER = "http://solver.test:8191"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36"
JPEG = b"\xff\xd8fake-image\xff\xd9"


class _Envelope(_StubResponse):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(content=json.dumps(payload).encode())  # (fork) JSON 经 response_json 从字节解析


class _Upstream:
    """solver 与图片主机合在一个会话桩里: 每过一次盾发一份新 cookie; ``statuses`` 依次决定图片应答."""

    def __init__(self, *statuses: int, clearance: bool = True) -> None:
        self.statuses = list(statuses)
        self.clearance = clearance
        self.solved: list[str] = []
        self.images: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        if url.startswith(SOLVER):
            payload = kwargs["json"]
            if payload["cmd"] != "request.get":
                return _Envelope({"status": "ok"})
            self.solved.append(payload["url"])
            cookies = [{"name": "cf_clearance", "value": f"FAKE-{len(self.solved)}", "domain": ".xslist.org"}]
            solution = {
                "url": payload["url"],
                "status": 200,
                "response": "<html><body>ok</body></html>",
                "userAgent": UA,
                "cookies": cookies if self.clearance else [],
            }
            return _Envelope({"status": "ok", "solution": solution})
        self.images.append({"url": url, **kwargs})
        status = self.statuses.pop(0) if self.statuses else 200
        if status == 200:
            return _StubResponse(content=JPEG, headers={"Content-Length": str(len(JPEG))}, stream=True)
        return _StubResponse(status=status, headers={"cf-mitigated": "challenge"}, stream=True)


def _stack(
    monkeypatch: pytest.MonkeyPatch, upstream: _Upstream, *, reuse: bool = True, data_dir: Path | None = None
) -> NetworkStack:
    hot = HotSettings.model_validate(
        {
            "network": {
                "browser": {"solver_url": SOLVER, "solver_reuse_clearance": reuse},
                "proxy_exits": {
                    "jp1": {"url": "http://jp1.exit.test:1", "region": "jp"},
                    "jp2": {"url": "http://jp2.exit.test:2", "region": "jp"},
                },
            },
            "scraping": {"site_config": {"xslist": {"proxy_exits": ["@pool"], "rate_limit": 100}}},
        }
    )
    stack = build_network_stack(hot, data_dir=data_dir)
    stub_web_session(monkeypatch, stack.web_client, upstream)

    async def no_sleep(_seconds: float, *_a: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return stack


async def test_image_download_uses_clearance_without_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream)

    assert await stack.web_client.download(IMAGE, tmp_path / "a.jpg")
    assert await stack.web_client.download(IMAGE, tmp_path / "b.jpg")

    assert (tmp_path / "a.jpg").read_bytes() == JPEG
    assert upstream.solved == [WARMUP]  # 一份记录接着用
    for call in upstream.images:
        assert call["cookies"] == {"cf_clearance": "FAKE-1"}
        assert call["headers"]["User-Agent"] == UA
        assert call["impersonate"] == "chrome"
        assert call["proxy"] is None
        assert call["discard_cookies"] is True


async def test_challenge_reverifies_and_never_pauses_an_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    upstream = _Upstream(403)
    stack = _stack(monkeypatch, upstream)

    assert await stack.web_client.download(IMAGE, tmp_path / "a.jpg")

    assert upstream.solved == [WARMUP, WARMUP]
    assert [call["cookies"]["cf_clearance"] for call in upstream.images] == ["FAKE-1", "FAKE-2"]
    assert [call["proxy"] for call in upstream.images] == [None, None]
    assert all(not entry["cooling"] for entry in stack.exit_health.snapshot())


async def test_challenged_twice_fails_without_pausing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    upstream = _Upstream(403, 403)
    stack = _stack(monkeypatch, upstream)

    status: list[int] = []
    assert not await stack.web_client.download(IMAGE, tmp_path / "a.jpg", status_out=status)

    assert status == [403]
    assert len(upstream.images) == 2
    assert all(not entry["cooling"] for entry in stack.exit_health.snapshot())


async def test_without_clearance_nothing_is_sent_to_the_site(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream(clearance=False)
    stack = _stack(monkeypatch, upstream)

    with pytest.raises(RequestError):
        await stack.web_client.request("GET", IMAGE)

    assert upstream.images == []


async def test_other_hosts_are_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream)

    await stack.web_client.request("GET", "https://img.example.test/a.jpg", stream=True)

    assert upstream.solved == []
    assert not upstream.images[0]["cookies"]


async def test_reuse_switched_off_never_opens_the_warmup_page(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream, reuse=False)

    with pytest.raises(RequestError):
        await stack.web_client.request("GET", IMAGE)

    assert upstream.solved == [] and upstream.images == []


async def test_no_clearance_cools_down_the_warmup_page(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream(clearance=False)
    stack = _stack(monkeypatch, upstream)

    for _ in range(3):
        with pytest.raises(RequestError):
            await stack.web_client.request("GET", IMAGE)

    assert upstream.solved == [WARMUP]


async def test_cooldown_expires_and_keeps_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream(clearance=False)
    stack = _stack(monkeypatch, upstream)
    clock = [1000.0]
    monkeypatch.setattr(solver_gate, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    with pytest.raises(RequestError):
        await stack.web_client.request("GET", IMAGE)
    with pytest.raises(RequestError) as cooling:
        await stack.web_client.request("GET", IMAGE)
    assert "solver gave no clearance" in str(cooling.value) and "cooling down" in str(cooling.value)

    upstream.clearance = True
    clock[0] += 601
    await stack.web_client.request("GET", IMAGE)

    assert upstream.solved == [WARMUP, WARMUP] and len(upstream.images) == 1


@pytest.mark.parametrize(
    "error",
    [
        asyncio.CancelledError(),
        SourceError(FailureReason.RATE_LIMITED, detail=BUDGET_EXHAUSTED_DETAIL),
        SourceError(FailureReason.CLOUDFLARE_CHALLENGE, detail=BROWSER_PAUSED_DETAIL),
        _cooling_error("xslist.org", 60.0, down=False),
    ],
    ids=["cancel", "budget", "browser_paused", "exits_cooling"],
)
async def test_cancel_and_unsent_requests_do_not_cool_down(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream)
    real = HttpClient.get_html
    pending = [error]

    async def get_html(self: HttpClient, url: str, *args: Any, **kwargs: Any) -> str:
        if pending:
            raise pending.pop()
        return await real(self, url, *args, **kwargs)

    monkeypatch.setattr(HttpClient, "get_html", get_html)

    with pytest.raises((asyncio.CancelledError, RequestError)):
        await stack.web_client.request("GET", IMAGE)
    await stack.web_client.request("GET", IMAGE)

    assert upstream.solved == [WARMUP] and len(upstream.images) == 1


@pytest.mark.parametrize(
    "error",
    [
        RequestError(WARMUP, RequestFailure(kind=FailureKind.HTTP_STATUS, status=429, message="HTTP 429 via solver")),
        SourceError(FailureReason.RATE_LIMITED, detail=WARMUP),
    ],
    ids=["http_429", "limit_page"],
)
async def test_real_rate_limit_cools_down(monkeypatch: pytest.MonkeyPatch, error: SourceError) -> None:
    assert error.reason is FailureReason.RATE_LIMITED
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream)
    asked: list[str] = []

    async def get_html(self: HttpClient, url: str, *args: Any, **kwargs: Any) -> str:
        asked.append(url)
        raise error

    monkeypatch.setattr(HttpClient, "get_html", get_html)

    for _ in range(3):
        with pytest.raises(RequestError):
            await stack.web_client.request("GET", IMAGE)

    assert asked == [WARMUP] and upstream.images == []


async def test_rejected_images_pause_downloads_but_not_page_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upstream = _Upstream(*[403] * 10)
    stack = _stack(monkeypatch, upstream)

    for name in ("a.jpg", "b.jpg", "c.jpg"):
        assert not await stack.web_client.download(IMAGE, tmp_path / name)

    assert len(upstream.images) == 3 and upstream.solved == [WARMUP] * 3
    gate = stack.web_client.clearance_gate
    assert isinstance(gate, SolverClearanceGate)
    backend = gate._browser._instances[BrowserBackendName.SOLVER]
    assert isinstance(backend, SolverBackend)
    assert not backend.direct_reuse_allowed("xslist")
    assert not backend._reuse_disabled("xslist")


class _ProxiedGate:
    def handles(self, host: str) -> bool:
        return True

    async def access(self, url: str) -> DirectAccess:
        return DirectAccess({"cf_clearance": "FAKE"}, UA, "chrome", "http://jp1.exit.test:1")

    def succeeded(self, url: str, access: DirectAccess) -> None: ...

    def rejected(self, url: str, access: DirectAccess, reason: str) -> None: ...


async def test_proxied_clearance_clears_the_previous_exit_name(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = _Upstream()
    stack = _stack(monkeypatch, upstream)
    stack.web_client.clearance_gate = _ProxiedGate()
    note_exit("https://other.example.test/a", "tokyo")

    await stack.web_client.request("GET", IMAGE)

    assert upstream.images[0]["proxy"] == "http://jp1.exit.test:1"
    assert last_exit() is None


class _SolverDown(_Upstream):
    """过盾服务连不上: 发给它的请求在连接阶段就失败."""

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        if url.startswith(SOLVER):
            raise RequestsError("Failed to connect to solver: Connection refused")
        return await super().request(method, url, **kwargs)


def _corner_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """记下每次走到角落小窗的 (来源, 允许开窗); 假装开得了窗且小窗拿得到页, 不开任何真窗口."""
    calls: list[tuple[str, bool]] = []

    async def fetch(
        _self: CornerWindowBackend, url: str, *, scope: str, allow_window: bool = True, **_: Any
    ) -> tuple[str | None, RequestFailure | None] | None:
        calls.append((scope, allow_window))
        return ("<html><body>from corner</body></html>", None) if allow_window else None

    monkeypatch.setattr(CornerWindowBackend, "fetch", fetch)
    monkeypatch.setattr(CornerWindowBackend, "can_open_window", lambda _self: True)
    return calls


async def test_xslist_pages_may_go_to_the_corner_window_but_the_avatar_only_uses_the_solver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _corner_calls(monkeypatch)
    upstream = _SolverDown()
    stack = _stack(monkeypatch, upstream, data_dir=tmp_path / "data")

    html, failure = await stack.browser.get_page("https://xslist.org/zh/model/1.html", scope="xslist")
    assert failure is None and html is not None and "from corner" in html
    assert ("xslist", True) in calls

    calls.clear()
    assert not await stack.web_client.download(IMAGE, tmp_path / "a.jpg")
    assert calls == []  # 头像那一路不碰小窗: 过盾记录只有过盾服务给得出
    assert upstream.images == []


async def test_avatar_is_retried_later_when_the_solver_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resource_store: ResourceStore
) -> None:
    upstream = _SolverDown()
    stack = _stack(monkeypatch, upstream)

    assert await resource_store.acquire(IMAGE, stack.web_client, kind="actor") is None

    problem = resource_store.problem(IMAGE)
    assert problem is not None and problem.transient, problem
    assert not resource_store.not_adopted(IMAGE)  # 不记成「没有这张图」
    assert not await resource_store.is_placeholder_address(IMAGE)
