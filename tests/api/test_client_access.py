"""(fork) 允许访问的网段: 网段写法、地址判定、中间件 (HTTP / WebSocket) 与经代理时的真实地址; 约定见 docs/dev/api.md."""

from __future__ import annotations

import ipaddress
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from httpx2 import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from amane.api.client_access import ClientAccessMiddleware, remote_client_host
from amane.api.middleware import LoggingMiddleware
from amane.config import HotSettings
from amane.config.access import (
    DEFAULT_ALLOWED_NETWORKS,
    client_allowed,
    log_access_policy,
    normalize_networks,
    parse_networks,
)
from amane.observability import setup_logging
from tests.api.conftest import make_app

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path

    from fastapi import FastAPI

_LOGGERS = ("amane", "amane.access", "amane.request")


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def captured(tmp_path: Path) -> Iterator[Callable[[], list[dict]]]:
    """按 test_middleware.py 的做法收日志: 复位后按正式配置起 logging, 在 stdlib logger 上挂 handler.

    不用 ``structlog.testing.capture_logs``: 正式配置开着 ``cache_logger_on_first_use``, 别的用例先用过的 logger
    不会改走它, 结果跟用例顺序有关.
    """
    for name in _LOGGERS:
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).disabled = False
    structlog.contextvars.clear_contextvars()
    structlog.reset_defaults()
    setup_logging(level="INFO", log_dir=tmp_path / "capture-logs")
    handler = _CaptureHandler()
    for name in ("amane.access", "amane.request"):
        logging.getLogger(name).addHandler(handler)
    yield lambda: [r.msg for r in handler.records if isinstance(r.msg, dict)]
    for name in _LOGGERS:
        logging.getLogger(name).handlers.clear()
    structlog.contextvars.clear_contextvars()


def _hot(networks: list[str]) -> HotSettings:
    return HotSettings.model_validate({"access": {"allowed_networks": networks}})


class TestNormalizeNetworks:
    def test_table(self):
        cases: list[tuple[list[object], list[str]]] = [
            (["192.168.0.0/16"], ["192.168.0.0/16"]),
            # 主机位清零; 单个地址成 /32 与 /128
            (["192.168.1.7/24"], ["192.168.1.0/24"]),
            (["10.0.0.5"], ["10.0.0.5/32"]),
            (["fd00::/8", "fe80::1"], ["fd00::/8", "fe80::1/128"]),
            # 去空白、空项, 规范化后重复的只留第一个
            (["  10.0.0.0/8 ", "", "   ", "10.1.2.3/8"], ["10.0.0.0/8"]),
            ([], []),
        ]
        for raw, expected in cases:
            assert normalize_networks(raw) == expected, raw

    def test_invalid_table(self):
        cases: list[tuple[list[object], str]] = [
            (["192.168.0.0/33"], "192.168.0.0/33"),
            (["home-lan"], "home-lan"),
            (["300.1.1.1"], "300.1.1.1"),
            (["10.0.0.0/8", "192.168.1"], "192.168.1"),
            ([5], "网段须是文字"),
        ]
        for raw, fragment in cases:
            with pytest.raises(ValueError, match="网段") as exc:
                normalize_networks(raw)
            assert fragment in str(exc.value), raw

    def test_settings_default_and_validation(self):
        assert HotSettings().access.allowed_networks == list(DEFAULT_ALLOWED_NETWORKS) == ["192.168.0.0/16"]
        assert _hot([" 10.0.0.9/8 ", ""]).access.allowed_networks == ["10.0.0.0/8"]
        with pytest.raises(ValidationError, match="网段写法不对"):
            _hot(["not-a-network"])

    def test_old_config_without_section_gets_default(self):
        """旧的 config.toml 没有 access 段: 加载后是默认网段, 不是空 (空 = 只有本机)."""
        loaded = HotSettings.load_lenient({})
        assert loaded.access.allowed_networks == ["192.168.0.0/16"]


class TestClientAllowed:
    def test_table(self):
        home = parse_networks(("192.168.0.0/16",))
        cases: list[tuple[str | None, tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...], bool]] = [
            # 本机永远放行, 网段为空也一样
            ("127.0.0.1", (), True),
            ("127.8.9.10", (), True),
            ("::1", (), True),
            ("::ffff:127.0.0.1", (), True),
            # 网段内外
            ("192.168.1.20", home, True),
            ("192.168.255.255", home, True),
            ("192.169.0.1", home, False),
            ("10.0.0.5", home, False),
            ("192.168.1.20", (), False),
            # IPv4 映射的 IPv6 按 IPv4 判; IPv6 区域号去掉
            ("::ffff:192.168.1.20", home, True),
            ("::ffff:10.0.0.5", home, False),
            ("fe80::1%eth0", parse_networks(("fe80::/10",)), True),
            ("fe80::1", home, False),
            # 不是 IP 地址的一律拒绝 (TCP 连接总有地址; 主机名、空串只会是伪造或出错)
            ("testclient", home, False),
            ("", home, False),
            ("localhost", home, False),
            # 没取到对端地址: 不当成本机
            (None, home, False),
        ]
        for host, networks, expected in cases:
            assert client_allowed(host, networks) is expected, (host, networks)

    def test_remote_client_host(self):
        cases: list[tuple[tuple[str, int] | None, str | None]] = [
            (("127.0.0.1", 1), None),
            (("::1", 1), None),
            (None, None),
            (("192.168.1.20", 1), "192.168.1.20"),
            (("10.0.0.5", 1), "10.0.0.5"),
        ]
        for client, expected in cases:
            assert remote_client_host({"type": "http", "client": client}) == expected, client


async def _hello(_request: object) -> PlainTextResponse:
    return PlainTextResponse("ok")


async def _ws(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text("hi")
    await websocket.close()


def _guarded_app(networks: list[str]) -> Starlette:
    app = Starlette(routes=[Route("/api/health", _hello), Route("/page", _hello), WebSocketRoute("/api/ws", _ws)])
    cold = SimpleNamespace(allowed_hosts=["test", "testserver"], trusted_origins=[], cors_origins=[])
    app.state.runtime = SimpleNamespace(config=SimpleNamespace(hot=_hot(networks), cold=cold))
    app.add_middleware(ClientAccessMiddleware)
    return app


@asynccontextmanager
async def _client(app: object, host: str) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, client=(host, 50000))  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class TestMiddleware:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_api_refuses_unknown_host_name(self):
        """(Q501) 域名指到本机的网页调不动接口 (DNS 重绑定); IP、localhost 与设好的名字照常, 页面本身不拦."""
        app = _guarded_app([])
        async with _client(app, "127.0.0.1") as client:
            for name, expected in (
                ("evil.example", 403),
                ("127.0.0.1:8000", 200),
                ("localhost:5173", 200),
                ("[::1]:8000", 200),
                ("test", 200),
            ):
                resp = await client.get("/api/health", headers={"host": name})
                assert resp.status_code == expected, name
            assert (await client.get("/page", headers={"host": "evil.example"})).status_code == 200
            app.state.runtime.config.hot = HotSettings.model_validate({"access": {"allowed_hosts": ["evil.example"]}})
            assert (await client.get("/api/health", headers={"host": "evil.example"})).status_code == 200

    def test_ws_refuses_unknown_host_name(self):
        """(Q501) WebSocket 握手同样查主机名: 重绑定后的网页连不上实时日志."""
        app = _guarded_app([])
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect("/api/ws", headers={"host": "evil.example"}) as ws,
            ):
                ws.receive_text()
            with client.websocket_connect("/api/ws") as ws:
                assert ws.receive_text() == "hi"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_http_table(self):
        app = _guarded_app(["192.168.0.0/16"])
        cases: list[tuple[str, str, int]] = [
            ("127.0.0.1", "/api/health", 200),
            ("192.168.1.20", "/api/health", 200),
            ("192.168.1.20", "/page", 200),
            ("10.0.0.5", "/api/health", 403),
            # 页面 (非 /api) 同样拦
            ("10.0.0.5", "/page", 403),
            ("172.16.0.9", "/page", 403),
        ]
        for host, path, expected in cases:
            async with _client(app, host) as client:
                resp = await client.get(path)
            assert resp.status_code == expected, (host, path)
            if expected == 403:
                assert host in resp.json()["detail"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_setting_applies_without_restart(self):
        """改设置立即生效: 同一个应用, 换掉热配置后放行结果跟着变."""
        app = _guarded_app(["192.168.0.0/16"])
        async with _client(app, "10.0.0.5") as client:
            assert (await client.get("/page")).status_code == 403
            app.state.runtime.config.hot = _hot(["10.0.0.0/8"])
            assert (await client.get("/page")).status_code == 200
            app.state.runtime.config.hot = _hot([])
            assert (await client.get("/page")).status_code == 403
        async with _client(app, "127.0.0.1") as client:
            # 留空 = 只有本机
            assert (await client.get("/page")).status_code == 200

    def test_websocket(self):
        app = _guarded_app(["192.168.0.0/16"])
        with TestClient(app, client=("192.168.1.20", 50000)) as tc, tc.websocket_connect("/api/ws") as ws:
            assert ws.receive_text() == "hi"
        with TestClient(app, client=("10.0.0.5", 50000)) as tc:
            with pytest.raises(WebSocketDisconnect) as exc, tc.websocket_connect("/api/ws"):
                pass
            assert exc.value.code == 1008

    @pytest.mark.asyncio(loop_scope="function")
    async def test_logs(self, captured: Callable[[], list[dict]]):
        """访问日志: 别的设备来的请求 (含被拒的) 记下来源地址, 本机的不记; 被拒的 WebSocket 单独记一条."""
        app = _guarded_app(["192.168.0.0/16"])
        app.add_middleware(LoggingMiddleware)
        for host in ("127.0.0.1", "192.168.1.20", "10.0.0.5"):
            async with _client(app, host) as client:
                await client.get("/page")
        with (
            TestClient(app, client=("10.0.0.6", 50000)) as tc,
            pytest.raises(WebSocketDisconnect),
            tc.websocket_connect("/api/ws"),
        ):
            pass
        records = [(e["event"], e.get("status"), e.get("client")) for e in captured()]
        assert records == [
            ("request completed", 200, None),
            ("request completed", 200, "192.168.1.20"),
            ("request completed", 403, "10.0.0.5"),
            ("websocket client denied", None, "10.0.0.6"),
        ]


class TestBehindProxy:
    """开发模式经 vite 代理: 后端看到的直连地址是 127.0.0.1, 真实地址在 X-Forwarded-For 最右边 (vite 追加)."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_forwarded_for_table(self):
        # 与 uvicorn 启动时默认的套法一致: ProxyHeadersMiddleware 在最外层, 只采信 127.0.0.1 / ::1 发来的头
        inner: Any = _guarded_app(["192.168.0.0/16"])  # uvicorn 与 starlette 的 ASGI 类型不通用
        app = ProxyHeadersMiddleware(inner, trusted_hosts="127.0.0.1,::1")
        cases: list[tuple[str, str | None, int]] = [
            # vite 转发局域网里的设备
            ("127.0.0.1", "192.168.1.20", 200),
            ("127.0.0.1", "10.0.0.5", 403),
            # 设备自己伪造 X-Forwarded-For: vite 追加真实地址在最右边, 采信的是它
            ("127.0.0.1", "127.0.0.1, 10.0.0.5", 403),
            ("127.0.0.1", "192.168.1.20, 10.0.0.5", 403),
            # 不是从 127.0.0.1 来的头一律不采信, 按直连地址判
            ("10.0.0.5", "127.0.0.1", 403),
            ("192.168.1.20", "10.0.0.5", 200),
            # 本机直接访问, 不带头
            ("127.0.0.1", None, 200),
        ]
        for peer, forwarded, expected in cases:
            headers = {"x-forwarded-for": forwarded} if forwarded is not None else {}
            async with _client(app, peer) as client:
                resp = await client.get("/page", headers=headers)
            assert resp.status_code == expected, (peer, forwarded)


@asynccontextmanager
async def _running(app: FastAPI, host: str) -> AsyncIterator[AsyncClient]:
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        async with _client(app, host) as client:
            yield client
    finally:
        await ctx.__aexit__(None, None, None)


class TestCreateApp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_allowed_networks_setting_decides_access(self, tmp_path: Path):
        """完整应用: ``access.allowed_networks`` 决定谁能访问, 本机永远可以."""
        cases: list[tuple[list[str], str, int]] = [
            (["192.168.0.0/16"], "192.168.1.20", 200),
            (["192.168.0.0/16"], "10.0.0.5", 403),
            (["10.0.0.0/8"], "10.0.0.5", 200),
            ([], "192.168.1.20", 403),
            ([], "127.0.0.1", 200),
        ]
        for index, (networks, host, expected) in enumerate(cases):
            root = tmp_path / str(index)
            app = make_app(_hot(networks), root / "data", root / "logs", root / "files")
            async with _running(app, host) as client:
                resp = await client.get("/api/health")
            assert resp.status_code == expected, (networks, host)

    def test_startup_log(self, captured: Callable[[], list[dict]]):
        """没开 API 口令又放行了局域网: 启动时记一条 warning."""
        cases: list[tuple[list[str], bool, list[tuple[str, str]]]] = [
            (
                ["192.168.0.0/16"],
                False,
                [("client access networks", "info"), ("lan access without api token", "warning")],
            ),
            (["192.168.0.0/16"], True, [("client access networks", "info")]),
            ([], False, [("client access networks", "info")]),
        ]
        seen = 0
        for networks, token_enabled, expected in cases:
            log_access_policy(networks, token_enabled=token_enabled)
            records = captured()[seen:]
            seen += len(records)
            assert [(entry["event"], entry["level"]) for entry in records] == expected, (networks, token_enabled)
