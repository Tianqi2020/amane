"""(fork) 从别的代理软件的查询接口读取正在使用的 Surfshark 节点."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from urllib.parse import quote

import pytest
import pytest_asyncio

from amane.net.nodes_in_use import node_codes, nodes_in_use

GROUP = "可换城市"
type Serve = Callable[[dict[str, str]], Awaitable[str]]


@pytest_asyncio.fixture
async def serve() -> AsyncGenerator[Serve]:
    """按路径回应给定内容的本机 HTTP 服务, 返回它的地址; 没有列出的路径回应 404."""
    servers: list[asyncio.Server] = []

    async def start(pages: dict[str, str]) -> str:
        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request = await reader.readuntil(b"\r\n\r\n")
            body = pages.get(request.split()[1].decode())
            status = "404 Not Found" if body is None else "200 OK"
            content = (body or "").encode()
            writer.write(f"HTTP/1.1 {status}\r\nContent-Length: {len(content)}\r\nConnection: close\r\n\r\n".encode())
            writer.write(content)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        servers.append(server)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    yield start
    for server in servers:
        server.close()


@pytest.mark.parametrize(
    ("name", "codes"),
    [
        pytest.param("加拿大 蒙特利尔 ca-mon", {"ca-mon"}, id="在最后"),
        pytest.param("美国 波士顿 us-bos（别处在用）", {"us-bos"}, id="后面有说明"),
        pytest.param("US-BOS", {"us-bos"}, id="大写"),
        pytest.param("DIRECT", set(), id="直连"),
        pytest.param("my-node abc-def us-bosto x-us-bos", set(), id="相似的文字"),
        pytest.param("", set(), id="空"),
    ],
)
def test_node_codes(name: str, codes: set[str]) -> None:
    assert node_codes(name) == codes


@pytest.mark.asyncio
async def test_selected_node_and_lingering_connections(serve: Serve) -> None:
    connections = [
        {"chains": ["日本 东京 jp-tok", "别的分组"]},
        {"chains": ["法国 巴黎 fr-par（虚拟）", GROUP]},
        {"chains": []},
    ]
    root = await serve(
        {
            f"/proxies/{quote(GROUP)}": json.dumps({"now": "加拿大 蒙特利尔 ca-mon", "type": "Selector"}),
            "/connections": json.dumps({"connections": connections}),
        }
    )
    urls = [f"{root}/proxies/{GROUP}"]
    assert await nodes_in_use(urls) == {"ca-mon"}
    assert await nodes_in_use(urls, lingering=True) == {"ca-mon", "fr-par"}
    assert await nodes_in_use([f"{root}/proxies/{quote(GROUP)}"], lingering=True) == {"ca-mon", "fr-par"}
    assert await nodes_in_use([]) == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pages",
    [
        pytest.param({}, id="没有这个分组"),
        pytest.param({"/proxies/a": "<html>", "/connections": "<html>"}, id="不是JSON"),
        pytest.param({"/proxies/a": '{"now": 1}', "/connections": '{"connections": null}'}, id="格式不符"),
    ],
)
async def test_unreadable_answers_count_as_unused(serve: Serve, pages: dict[str, str]) -> None:
    good = await serve({"/proxies/b": json.dumps({"now": "ca-mon"})})
    root = await serve(pages)
    urls = [f"{root}/proxies/a", "http://127.0.0.1:1/proxies/a", "http://[bad/proxies/a", f"{good}/proxies/b"]
    assert await nodes_in_use(urls, lingering=True) == {"ca-mon"}
