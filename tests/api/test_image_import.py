"""(fork) 手动导入图片: 影片封面 / 海报 / 剧照与演员头像."""

import io
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from amane.db.models import FacetKind

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import AsyncClient

    from amane.db import Repository


def _jpeg(size: tuple[int, int], color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _upload(data: bytes, name: str = "img.jpg") -> dict:
    return {"file": (name, data, "image/jpeg")}


@pytest.mark.asyncio(loop_scope="function")
async def test_import_thumb_locks_and_recrops_poster(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    meta = await repo.upsert_metadata(number="IMP-001", thumb_urls=["https://e/t.jpg"], poster_urls=["https://e/p.jpg"])
    resp = await client.post(f"metadata/{meta.id}/images/thumb", files=_upload(_jpeg((800, 538))))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    data = body["metadata"]
    assert data["thumb_urls"][0].startswith("/api/resources/")
    assert data["thumb_urls"][1:] == ["https://e/t.jpg"]
    assert "thumb_urls" in data["locked_fields"]
    assert body["poster_recropped"] is True
    assert data["poster_urls"][0].startswith("/api/resources/")
    assert data["poster_urls"][1:] == ["https://e/p.jpg"]
    assert "poster_urls" not in data["locked_fields"]  # 派生海报不锁: 以后仍从锁定的封面重裁


@pytest.mark.asyncio(loop_scope="function")
async def test_import_thumb_keeps_locked_poster(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMP-002", poster_urls=["https://e/p.jpg"])
    locked = await client.post(f"metadata/{meta.id}/images/poster", files=_upload(_jpeg((379, 538))))
    assert locked.status_code == 200
    poster = locked.json()["metadata"]["poster_urls"]
    assert "poster_urls" in locked.json()["metadata"]["locked_fields"]
    resp = await client.post(f"metadata/{meta.id}/images/thumb", files=_upload(_jpeg((800, 538), "green")))
    body = resp.json()
    assert body["poster_recropped"] is False and body["note"]
    assert body["metadata"]["poster_urls"] == poster


@pytest.mark.asyncio(loop_scope="function")
async def test_import_extrafanart_appends_to_first_group(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(
        number="IMP-003", extrafanart_urls={"dmm": ["https://e/1.jpg"], "javdb": ["https://e/j.jpg"]}
    )
    resp = await client.post(f"metadata/{meta.id}/images/extrafanart", files=_upload(_jpeg((800, 450))))
    assert resp.status_code == 200
    groups = resp.json()["metadata"]["extrafanart_urls"]
    assert list(groups) == ["manual", "javdb"]
    assert groups["manual"][0] == "https://e/1.jpg" and groups["manual"][1].startswith("/api/resources/")
    assert "extrafanart" in resp.json()["metadata"]["locked_fields"]


@pytest.mark.asyncio(loop_scope="function")
async def test_import_rejects_bad_input(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMP-004")
    bad = await client.post(f"metadata/{meta.id}/images/thumb", files=_upload(b"hello", "a.txt"))
    assert bad.status_code == 400
    assert (await client.post(f"metadata/{meta.id}/images/trailer", files=_upload(_jpeg((10, 10))))).status_code == 422
    assert (await client.post("metadata/99999/images/thumb", files=_upload(_jpeg((10, 10))))).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_import_actor_image(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="IMP-ACT-1", actors=["ImportMe"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "ImportMe")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.image_urls = ["https://img/orig.jpg"]
    await repo.save_actor(actor)
    resp = await client.post(f"actors/{actor_id}/image", files=_upload(_jpeg((300, 400))))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["image_urls"][0].startswith("/api/resources/")
    assert data["image_urls"][1:] == ["https://img/orig.jpg"]
    assert "image_urls" in data["locked_fields"]


def _noise(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.effect_noise((400, 300), 80).convert("RGB").save(buf, format=fmt)
    return buf.getvalue()


def _gray_tail() -> bytes:
    """只传了上半截又补上结束标记: 解得开, 下面是一整片灰."""
    data = _noise("JPEG")
    return data[: len(data) // 2] + b"\xff\xd9"


BROKEN = {
    "half_jpeg": (lambda: _noise("JPEG")[:4000], "image_truncated"),
    "half_png": (lambda: _noise("PNG")[:4000], "image_truncated"),
    "gray_tail": (_gray_tail, "image_gray_tail"),
    "web_page": (lambda: b"<!DOCTYPE html>\n<html></html>", "image_web_page"),
    "text": (lambda: b"hello", "image_unrecognized"),
}


@pytest.mark.parametrize("name", list(BROKEN))
@pytest.mark.asyncio(loop_scope="function")
async def test_import_rejects_broken_file(client: AsyncClient, repo: Repository, app: FastAPI, name: str) -> None:
    make, code = BROKEN[name]
    meta = await repo.upsert_metadata(number="IMP-010", thumb_urls=["https://e/t.jpg"])
    assert meta.id is not None

    resp = await client.post(f"metadata/{meta.id}/images/thumb", files=_upload(make()))

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == code
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.thumb_urls == ["https://e/t.jpg"]
    assert not after.locked_fields
    store = app.state.runtime.resource_store
    assert not [p for p in store.data_dir.rglob("*") if p.is_file() and p.suffix in (".jpg", ".png", ".part")]


@pytest.mark.asyncio(loop_scope="function")
async def test_import_rejects_broken_avatar(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="IMP-ACT-2", actors=["BrokenImport"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "BrokenImport")

    resp = await client.post(f"actors/{actor_id}/image", files=_upload(_noise("JPEG")[:4000]))

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "image_truncated"
    actor = await repo.get_actor(actor_id)
    assert actor is not None and not actor.image_urls
