"""(fork, Q135) 改了 NFO 之后按路径让 Emby 刷新对应条目 (开关默认关)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from httpx2 import AsyncClient, MockTransport, Request, Response

from amane.config import MediaServerConfig
from amane.db.models import Metadata
from amane.media import write_nfo
from amane.media_server import MediaServerClient
from amane.nfo_changes import drain, refresh_changed_nfos

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.asyncio(loop_scope="function")

ITEMS = [
    {"Id": "11", "Path": "/volume1/media/系列/AB-1/AB-1.mp4", "IsFolder": False},
    {"Id": "22", "Path": "/volume1/media/系列/CD-2", "IsFolder": True},
]


def _client(config: MediaServerConfig, posts: list[str]) -> MediaServerClient:
    def handle(request: Request) -> Response:
        if request.method == "POST":
            posts.append(f"{request.url.path}?{request.url.query.decode()}")
            return Response(204)
        return Response(200, json={"Items": ITEMS, "TotalRecordCount": len(ITEMS)})

    return MediaServerClient(config, client=AsyncClient(transport=MockTransport(handle)))


@pytest.mark.parametrize("enabled", [True, False])
async def test_written_nfo_refreshes_the_emby_item(tmp_path: Path, enabled: bool) -> None:
    drain()
    config = MediaServerConfig(url="http://emby.test", api_key="k", refresh_after_nfo=enabled)
    for folder in ("AB-1", "CD-2"):
        assert await write_nfo(Metadata(number=folder, title="t"), tmp_path / "系列" / folder / f"{folder}.nfo")
    posts: list[str] = []

    await refresh_changed_nfos(config, client_factory=lambda cfg: _client(cfg, posts))

    expected = [
        "/Items/11/Refresh?MetadataRefreshMode=Default",
        "/Items/22/Refresh?MetadataRefreshMode=Default&Recursive=true",
    ]
    assert sorted(posts) == (expected if enabled else [])
    assert drain() == []
