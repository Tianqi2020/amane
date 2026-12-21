"""(fork) 删除弃置片的数据: 只对已弃置的片生效; 全部删除要二次确认; 只删项目数据, NAS / 115 上的文件一概不动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import FacetKind
from amane.lineage.runtime import get_store as get_lineage_store
from amane.media.discard_data import discard_film_resources
from amane.media.resource_store import DISCARDED_DIRNAME
from tests.media.test_discard_data import COVER, POSTER, STILL, TRAILER, _put

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.models import Metadata
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NAS_VIDEO = b"nas-video-bytes"
NAS_RAR = b"rar-on-115"


class _World:
    """一部弃置片、一部没弃置的片, 各自的数据目录文件与假装的 NAS / 115 文件."""

    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.nas = tmp_path / "nas"
        self.up = tmp_path / "upload115"
        self.nas.mkdir()
        self.up.mkdir()
        self.nas_video = self.nas / "KEEP-001" / "KEEP-001.mp4"
        self.nas_nfo = self.nas / "ABC-123" / "ABC-123.nfo"
        self.rar = self.up / "ABC-123.rar"
        self.data = self.up / "ABC-123.data"
        self.gone: Metadata
        self.kept: Metadata

    async def build(self) -> None:
        for path, data in ((self.nas_video, NAS_VIDEO), (self.nas_nfo, b"<movie/>"), (self.rar, NAS_RAR)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.data.write_bytes(b"data-pack")
        self.gone = await self.repo.upsert_metadata(
            number="ABC-123",
            title="弃置片",
            actors=["演员甲"],
            tags=["标签甲"],
            studio="片商甲",
            thumb_urls=[COVER],
            poster_urls=[POSTER],
            trailer_urls=[TRAILER],
            extrafanart_urls={"dmm": [STILL]},
        )
        self.kept = await self.repo.upsert_metadata(
            number="KEEP-001",
            title="留下的",
            actors=["演员甲"],
            tags=["标签甲"],
            thumb_urls=["https://img.example/keep.jpg"],
        )
        assert self.gone.id is not None and self.kept.id is not None
        self.paths = {
            u: await _put(self.store, u, b"x-" + u.encode())
            for u in (COVER, POSTER, TRAILER, STILL, "https://img.example/keep.jpg")
        }
        record = DiscardRecord(
            reasons=["画质差"],
            comment="c",
            archives=[
                DiscardedArchive(
                    library_id=1,
                    archive_path=str(self.rar),
                    data_path=str(self.data),
                    video=DiscardedMember(path=str(self.nas / "ABC-123" / "ABC-123.mp4"), size=1),
                )
            ],
        )
        gone = await self.repo.apply_metadata_discard(self.gone.id, record, [])
        assert gone is not None
        await discard_film_resources(self.repo, self.store, gone)

    def nas_untouched(self) -> None:
        assert self.nas_video.read_bytes() == NAS_VIDEO
        assert self.nas_nfo.read_bytes() == b"<movie/>"
        assert self.rar.read_bytes() == NAS_RAR
        assert self.data.read_bytes() == b"data-pack"


@pytest_asyncio.fixture
async def world(repo: Repository, app, tmp_path: Path) -> _World:
    world = _World(repo, app.state.runtime.resource_store, tmp_path)
    await world.build()
    return world


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_one_removes_db_data_and_discarded_files_only(client: AsyncClient, world: _World) -> None:
    assert world.gone.id is not None and world.kept.id is not None
    moved = [p for p in world.store.data_dir.joinpath(DISCARDED_DIRNAME).rglob("*") if p.is_file()]
    assert moved, "弃置片的缓存文件应已在 discarded/ 里"

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted"] == 1 and body["numbers"] == ["ABC-123"]
    # 数据库: 弃置片没了, 别的片的数据与关联都在
    assert await world.repo.get_metadata(world.gone.id) is None
    kept = await world.repo.get_metadata(world.kept.id)
    assert kept is not None and kept.actors == ["演员甲"] and kept.tags == ["标签甲"]
    actor_items, _ = await world.repo.list_facets(FacetKind.ACTOR, limit=10)
    assert {i.name: i.count for i in actor_items} == {"演员甲": 1}
    # discarded/ 里它的文件没了, 别的片的缓存文件原样
    assert not [p for p in world.store.data_dir.joinpath(DISCARDED_DIRNAME).rglob("*") if p.is_file()]
    assert await world.store.get_by_url(COVER) is None
    assert world.paths["https://img.example/keep.jpg"].is_file()
    assert await world.store.get_by_url("https://img.example/keep.jpg") is not None
    # NAS / 115 上的文件一概不动
    world.nas_untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_one_refuses_when_not_discarded_or_missing(client: AsyncClient, world: _World) -> None:
    assert world.kept.id is not None

    not_discarded = await client.delete(f"metadata/{world.kept.id}/discarded-data")
    missing = await client.delete("metadata/99999/discarded-data")

    assert not_discarded.status_code == 409 and missing.status_code == 404
    assert await world.repo.get_metadata(world.kept.id) is not None
    assert world.paths["https://img.example/keep.jpg"].is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_all_requires_matching_confirm(client: AsyncClient, world: _World) -> None:
    for body in ({}, {"confirm": "2"}, {"confirm": "0"}, {"confirm": "abc"}):
        response = await client.request("DELETE", "metadata/discarded-data", json=body)
        assert response.status_code in (409, 422), (body, response.text)
    assert await world.repo.get_metadata(world.gone.id or 0) is not None  # 一部都没删
    world.nas_untouched()

    response = await client.request("DELETE", "metadata/discarded-data", json={"confirm": "1"})

    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 1
    assert await world.repo.get_metadata(world.gone.id or 0) is None
    assert await world.repo.get_metadata(world.kept.id or 0) is not None
    world.nas_untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_all_with_no_discarded_films_is_a_noop(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="KEEP-001")

    response = await client.request("DELETE", "metadata/discarded-data", json={"confirm": "0"})

    assert response.status_code == 200 and response.json()["deleted"] == 0
    assert await repo.get_metadata(1) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_shared_files_survive_while_another_film_uses_them(client: AsyncClient, world: _World) -> None:
    """已弃置片与没弃置的片共用的缓存文件 (同号另一版本共用封面) 不随之删除."""
    await world.repo.upsert_metadata(number="ABC-123", variant="2009", thumb_urls=[COVER])
    cover_row = await world.store.get_by_url(COVER)
    assert cover_row is not None
    await world.store.relocate(COVER, to_discarded=False)  # 共用的封面本来就留在原处

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 200, response.text
    assert world.store.full_path((await world.store.get_by_url(COVER)) or cover_row).is_file()


@pytest.mark.asyncio(loop_scope="function")
async def test_lineage_records_of_the_film_are_deleted_too(client: AsyncClient, world: _World) -> None:
    lineage = get_lineage_store()
    assert lineage is not None and world.gone.id is not None and world.kept.id is not None
    for meta in (world.gone, world.kept):
        await lineage.record_judgment(
            {"number": meta.number, "variant": "", "metadata_id": meta.id},
            [{"site_key": "dmm", "verdict": "ok"}],
            [{"field": "title", "value_hash": "h", "origin": "scrape", "value": '"t"'}],
            source="test",
        )
    before = {r["number"] for r in await lineage.rows("identity_judgments")}
    assert before == {"ABC-123", "KEEP-001"}

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 200, response.text
    assert response.json()["lineage_error"] is None and response.json()["lineage_rows"] >= 2, response.text
    assert {r["number"] for r in await lineage.rows("identity_judgments", current=False)} == {"KEEP-001"}
    assert {r["number"] for r in await lineage.rows("field_values", current=False)} == {"KEEP-001"}
