"""服务器列表下不动时不每次调用都重下 (Q413)."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from amane.net.surfshark import NodeCatalog, ServerListError

if TYPE_CHECKING:
    from pathlib import Path

_ENTRY = {
    "country": "Japan",
    "countryCode": "JP",
    "location": "Tokyo",
    "connectionName": "jp-tok.prod.surfshark.com",
    "pubKey": "k",
    "tags": [],
}


@pytest.mark.asyncio
async def test_a_failed_list_download_is_not_repeated_on_the_next_call(tmp_path: Path) -> None:
    """(Q413) 缓存过期、下载一直失败: 沿用旧缓存, 紧接着的调用不再发请求."""
    path = tmp_path / "servers.json"
    path.write_text(json.dumps([_ENTRY]), encoding="utf-8")
    os.utime(path, (0, 0))  # 早就过期
    calls: list[int] = []

    async def download() -> bytes:
        calls.append(1)
        raise ServerListError("取不到")

    catalog = NodeCatalog(path, download)

    assert len(await catalog.nodes()) == 1
    assert len(await catalog.nodes()) == 1
    assert len(calls) == 1
