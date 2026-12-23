"""(fork) GET /network/surfshark/nodes: 设置页挑选节点用的列表."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx2 import AsyncClient as HttpxClient

from amane.api.routes import surfshark as route
from amane.net.surfshark import NodeCatalog, ServerListError

_NODE = {
    "connectionName": "us-bos.prod.example.com",
    "pubKey": "KEY",
    "country": "United States",
    "countryCode": "US",
    "location": "Boston",
    "load": 12,
    "tags": ["virtual"],
}


@pytest.mark.asyncio
async def test_nodes_are_listed_without_addresses(
    client: HttpxClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取不到列表时说明原因, 取到后只给短名、城市与负载."""
    replies: list[bytes | ServerListError] = [
        ServerListError("取不到 Surfshark 服务器列表: HTTP 503"),
        json.dumps([_NODE]).encode(),
    ]

    async def download() -> bytes:
        item = replies.pop(0)
        if isinstance(item, ServerListError):
            raise item
        return item

    catalog = NodeCatalog(tmp_path / "servers.json", download)
    monkeypatch.setattr(route, "node_catalog", lambda *_: catalog)
    failed = await client.get("network/surfshark/nodes")
    assert failed.status_code == 502 and "HTTP 503" in failed.json()["detail"]
    body = (await client.get("network/surfshark/nodes")).json()
    assert body == {"nodes": [{"code": "us-bos", "country_code": "US", "city": "Boston", "load": 12, "virtual": True}]}
