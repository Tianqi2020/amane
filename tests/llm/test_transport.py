"""(fork) 大模型的传输客户端: 本机服务直连, 其余走代理."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx2 import Timeout

from amane.enums import ApiType
from amane.llm.model import build_model
from amane.llm.transport import llm_http_client


class Server:
    """只记请求行、固定答复 200 的服务; 同时充当模型服务与 HTTP 代理."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.port = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        self.lines.append(head.split(b"\r\n", 1)[0].decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()


@pytest_asyncio.fixture
async def servers() -> AsyncGenerator[tuple[Server, Server]]:
    model, proxy = Server(), Server()
    running = []
    for server in (model, proxy):
        listener = await asyncio.start_server(server.serve, "127.0.0.1", 0)
        server.port = listener.sockets[0].getsockname()[1]
        running.append(listener)
    yield model, proxy
    for listener in running:
        listener.close()
        await listener.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_local_service_is_reached_directly(
    servers: tuple[Server, Server], monkeypatch: pytest.MonkeyPatch, host: str, configured: bool
) -> None:
    """设置里的代理与环境变量里的代理都不经过."""
    model, proxy = servers
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    base_url = f"http://{host}:{model.port}/v1"
    setting = f"http://127.0.0.1:{proxy.port}" if configured else None
    async with llm_http_client(base_url, proxy=setting, timeout=5) as client:
        assert (await client.get(f"{base_url}/models")).status_code == 200
    assert model.lines == ["GET /v1/models HTTP/1.1"] and proxy.lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", ["http://model.example/v1", "http://192.0.2.1:8080/v1", "", None])
async def test_other_services_use_the_proxy(servers: tuple[Server, Server], base_url: str | None) -> None:
    model, proxy = servers
    target = base_url or "http://api.example/v1"
    async with llm_http_client(base_url, proxy=f"http://127.0.0.1:{proxy.port}", timeout=5) as client:
        assert (await client.get(f"{target}/models")).status_code == 200
    assert proxy.lines == [f"GET {target}/models HTTP/1.1"] and model.lines == []


@pytest.mark.parametrize("sdk_retries_timeouts", [True, False])
@pytest.mark.parametrize("api_type", [ApiType.CHAT, ApiType.RESPONSE, ApiType.ANTHROPIC])
@pytest.mark.parametrize("seconds", [4.0, 5.0, 6.0])
def test_configured_timeout_is_the_one_the_sdk_uses(
    api_type: ApiType, seconds: float, sdk_retries_timeouts: bool
) -> None:
    """(fork) 正好 5 秒是传输客户端自带的默认值, SDK 据此改用自己的 600 秒 (审计翻译组 3)."""
    model = build_model(
        api_type,
        base_url="http://127.0.0.1:1/v1",
        api_key="k",
        model="m",
        http_client=llm_http_client("http://127.0.0.1:1/v1", proxy=None, timeout=seconds),
        sdk_retries_timeouts=sdk_retries_timeouts,
    )
    timeout = model.client.timeout
    assert isinstance(timeout, Timeout)
    assert (timeout.connect, timeout.read, timeout.write) == (seconds, seconds, seconds)
