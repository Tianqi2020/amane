"""GET /sr/pending: 整理前检查还有多少海报待超分."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PIL import Image

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_counts_posters_by_library(app: FastAPI, client: AsyncClient, tmp_path: Path):
    runtime = app.state.runtime
    store = runtime.resource_store
    api_repo = runtime.repo

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (800, 538), "blue").save(dest)
        return True

    res = await store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
    assert res is not None
    lib = await api_repo.create_library(name="lib", path=str(tmp_path / "lib"))
    other = await api_repo.create_library(name="other", path=str(tmp_path / "other"))
    meta = await api_repo.upsert_metadata("A-001", poster_urls=[f"/api/resources/{store.url_hash(res.url)}"])
    await api_repo.create_media_file(lib.id, path=str(tmp_path / "lib" / "A-001.mp4"), metadata_id=meta.id)

    everything = await client.get("sr/pending")
    assert everything.status_code == 200
    assert everything.json() == {"enabled": False, "pending_posters": 1, "pending_media_files": 1}
    assert (await client.get("sr/pending", params={"library_id": lib.id})).json()["pending_posters"] == 1
    assert (await client.get("sr/pending", params={"library_id": other.id})).json()["pending_posters"] == 0
