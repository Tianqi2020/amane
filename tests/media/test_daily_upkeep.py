"""(fork) 图片资源的每日维护: 下载临时文件的清理与占位图扫描."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Resource
from amane.media.daily_upkeep import remove_stale_parts

if TYPE_CHECKING:
    from pathlib import Path

    from amane.media import ResourceStore

_UUID = "0123456789abcdef" * 2
_NAME = "a1b2c3d4e5f60718"


@pytest.mark.asyncio
async def test_only_own_old_unregistered_temps_are_removed(resource_store: ResourceStore, tmp_path: Path) -> None:
    base = tmp_path / "resources"
    old = time.time() - 2 * 24 * 3600

    def make(rel: str, *, mtime: float = old) -> Path:
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (mtime, mtime))
        return path

    ours = [
        make(f"a1/{_NAME}.{_UUID}.part.mp4"),
        make(f"a1/{_NAME}.{_UUID}.part.mp4.89abcdef.part"),
        make(f"a1/{_NAME}.{_UUID}.part.jpg"),
        make(f"a1/{_NAME}.jpg.89abcdef.part"),
        make(f"_import/{_UUID}.part"),
    ]
    registered = f"a1/{_NAME}.{_UUID}.part.png"
    kept = [
        make(f"a1/{_NAME}.{_UUID}.part.gif", mtime=time.time() - 3600),  # 还不到一天
        make(registered),
        make("a1/movie.part1.mp4"),
        make("a1/holiday.part"),
        make(f"a1/{_NAME}.jpg"),
    ]
    async with resource_store._session() as session:
        session.add(Resource(url="http://x/registered.png", file_path=registered, content_hash="h", size=1))
        await session.commit()

    removed = await remove_stale_parts(resource_store)

    assert sorted(removed) == sorted(ours)
    assert all(not p.exists() for p in ours) and all(p.exists() for p in kept)
