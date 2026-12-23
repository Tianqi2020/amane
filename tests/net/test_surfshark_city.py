"""设置里的密钥 + 服务器列表里的城市 = 可以连接的节点."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from amane.config.manager import SurfsharkConfig
from amane.net.mihomo_line import LineError
from amane.net.surfshark import NodeCatalog, ServerListError
from amane.net.surfshark_city import surfshark_city

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

KEY, NODE_KEY = "A" * 43 + "=", "B" * 42 + "A="


async def _list() -> bytes:
    cities = [
        {
            "connectionName": f"{code}.node.example",
            "pubKey": NODE_KEY,
            "country": "X",
            "countryCode": "US",
            "location": "X",
        }
        for code in ("us-nyc", "us-bos")
    ]
    return json.dumps(cities).encode()


async def _no_list() -> bytes:
    raise ServerListError("取不到 Surfshark 服务器列表: HTTP 503")


@pytest.mark.asyncio
async def test_city_joins_the_account_and_the_list(tmp_path: Path) -> None:
    account = SurfsharkConfig(private_key=f" {KEY}\n", address="10.0.0.2 ")
    node = await surfshark_city("us-bos", account, NodeCatalog(tmp_path / "servers.json", _list))
    assert (node.host, node.port, node.public_key) == ("us-bos.node.example", 51820, NODE_KEY)
    assert (node.private_key, node.address) == (KEY, "10.0.0.2")


@pytest.mark.parametrize(
    ("code", "key", "download", "says"),
    [
        pytest.param("us-bos", "", _list, "还没填 Surfshark 的密钥", id="没填密钥"),
        pytest.param("us-bos", "abc", _list, "私钥不对", id="密钥不完整"),
        pytest.param("us-xxx", KEY, _list, "没有节点 us-xxx", id="城市下架了"),
        pytest.param("us-bos", KEY, _no_list, "HTTP 503", id="取不到列表"),
    ],
)
@pytest.mark.asyncio
async def test_city_that_cannot_be_used(
    tmp_path: Path, code: str, key: str, download: Callable[[], Awaitable[bytes]], says: str
) -> None:
    catalog = NodeCatalog(tmp_path / "servers.json", download)
    with pytest.raises(LineError, match=says) as caught:
        await surfshark_city(code, SurfsharkConfig(private_key=key), catalog)
    assert not key or key not in str(caught.value)
