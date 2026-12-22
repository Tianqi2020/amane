"""(fork) 删除弃置片的数据: 只对已弃置的片生效; 全部删除要二次确认; 只删项目数据, NAS / 115 上的文件一概不动."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.holds import HoldReason
from amane.db.models import FacetKind
from amane.db.repos import HoldEntry
from amane.enums import TaskType
from amane.handlers import DiscardRestorePayload
from amane.lineage.runtime import get_store as get_lineage_store
from amane.media.discard_data import (
    PENDING_FILE,
    DeleteStores,
    discard_film_resources,
    finish_pending_deletes,
)
from amane.media.resource_store import DISCARDED_DIRNAME, ResourceStore
from amane.sources.film_delete import delete_film_sources
from tests.media.test_discard_data import COVER, POSTER, STILL, TRAILER, _put

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.models import Metadata
    from amane.db.repository import Repository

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
    digest = (await client.get("metadata/discarded-data/summary")).json()["ids_digest"]
    for body in (
        {},
        {"confirm": "2", "ids_digest": digest},
        {"confirm": "0", "ids_digest": digest},
        {"confirm": "abc", "ids_digest": digest},
        {"confirm": "1"},
        {"confirm": "1", "ids_digest": "0" * 64},
    ):
        response = await client.request("DELETE", "metadata/discarded-data", json=body)
        assert response.status_code in (409, 422), (body, response.text)
    assert await world.repo.get_metadata(world.gone.id or 0) is not None  # 一部都没删
    world.nas_untouched()

    response = await client.request("DELETE", "metadata/discarded-data", json={"confirm": "1", "ids_digest": digest})

    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 1
    assert await world.repo.get_metadata(world.gone.id or 0) is None
    assert await world.repo.get_metadata(world.kept.id or 0) is not None
    world.nas_untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_all_with_no_discarded_films_is_a_noop(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="KEEP-001")

    digest = (await client.get("metadata/discarded-data/summary")).json()["ids_digest"]
    response = await client.request("DELETE", "metadata/discarded-data", json={"confirm": "0", "ids_digest": digest})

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


async def _first_layer(app, *, number: str, film_id: int | None, url: str, body: bytes) -> None:
    store = app.state.runtime.sources_store
    conn = await store.connection()
    sha = (await store.pages.put_many([(body, "text/html")]))[0]
    async with store.write_lock:
        cur = await conn.execute(
            "INSERT INTO snapshots (created_at, code_version, source, subject_kind, subject_key, metadata_id, site_key, payload_sha256, "
            "payload, detail_url, fetched_at, page_shas) VALUES ('2026-01-01', 'v', 't', 'movie', ?, ?, 'dmm', ?, ?, ?, "
            "'2026-01-01', ?)",
            (number, film_id, sha, b"x", url, json.dumps([sha])),
        )
        await conn.execute(
            "INSERT INTO page_fetches (created_at, code_version, source, snapshot_id, url, fetched_at, page_sha256) "
            "VALUES ('2026-01-01', 'v', 't', ?, ?, '2026-01-01', ?)",
            (cur.lastrowid, url, sha),
        )
        await conn.commit()


async def _subjects(app, table: str) -> set[str]:
    conn = await app.state.runtime.sources_store.connection()
    async with conn.execute(f"SELECT subject_key FROM {table}") as cur:
        return {r[0] async for r in cur}


@pytest.mark.asyncio(loop_scope="function")
async def test_first_layer_only_loses_what_belongs_to_the_film_and_is_backed_up(
    client: AsyncClient, world: _World, app, repo: Repository
) -> None:
    assert world.gone.id is not None and world.kept.id is not None
    await _first_layer(app, number="ABC-123", film_id=world.gone.id, url="https://s/abc", body=b"<abc>")
    await _first_layer(app, number="ABC-123", film_id=None, url="https://s/abc-nfo", body=b"<abc-nfo>")
    await _first_layer(app, number="KEEP-001", film_id=world.kept.id, url="https://s/keep", body=b"<keep>")
    await _first_layer(app, number="SHARED-1", film_id=None, url="https://s/other", body=b"<abc>")  # 同一页面别处也引用

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 200, response.text
    assert response.json()["sources_error"] is None
    assert await _subjects(app, "snapshots") == {"KEEP-001", "SHARED-1"}
    pages = app.state.runtime.sources_store.pages
    stored = set(await pages.list_shas(None, 100))
    assert stored == {hashlib.sha256(b).hexdigest() for b in (b"<abc>", b"<keep>")}  # 只有专属页面没了
    backups = "".join(p.read_text(encoding="utf-8") for p in (world.store.data_dir / "archive").glob("*.jsonl"))
    assert '"discard_delete:metadata"' in backups and '"discard_delete:snapshots"' in backups
    assert '"discard_delete:pages"' in backups


@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_is_deleted_when_layers_or_backup_are_unavailable(
    client: AsyncClient, world: _World, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.gone.id is not None
    for target, value in (
        ("amane.db.raw_archive.archive_rows", lambda rows: False),
        ("amane.lineage.store.LineageStore.check_writable", _boom),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(target, value)
            response = await client.delete(f"metadata/{world.gone.id}/discarded-data")
        assert response.status_code == 503, (target, response.text)
        assert await world.repo.get_metadata(world.gone.id) is not None


async def _boom(*_a: object, **_k: object) -> None:
    raise OSError("locked")


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_left_over_is_finished_on_startup(
    client: AsyncClient, world: _World, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.gone.id is not None
    with monkeypatch.context() as patch:
        patch.setattr("amane.lineage.store.LineageStore.delete_film_records", _boom)
        response = await client.delete(f"metadata/{world.gone.id}/discarded-data")
    assert response.status_code == 200 and response.json()["lineage_error"]
    pending = world.store.data_dir / PENDING_FILE
    assert pending.is_file()

    runtime = app.state.runtime
    await finish_pending_deletes(world.repo, world.store, DeleteStores(runtime.lineage_store, runtime.sources_store))

    assert not pending.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_busy_film_refuses_deletion(client: AsyncClient, world: _World, stop_worker: None) -> None:
    assert world.gone.id is not None
    await world.repo.create_task(
        task_type=TaskType.DISCARD_RESTORE, payload=DiscardRestorePayload(metadata_id=world.gone.id)
    )

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 409, response.text
    assert await world.repo.get_metadata(world.gone.id) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_all_without_a_count_is_refused_in_code(world: _World) -> None:
    with pytest.raises(ValueError, match="确认数量"):
        await world.repo.delete_discarded_metadata()
    assert await world.repo.get_metadata(world.gone.id or 0) is not None


@pytest.mark.parametrize("rel", ["../../outside.jpg", "C:/outside.jpg"])
@pytest.mark.asyncio(loop_scope="function")
async def test_crafted_resource_paths_never_touch_outside_files(
    client: AsyncClient, world: _World, tmp_path: Path, rel: str
) -> None:
    assert world.gone.id is not None
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"precious")
    row = await world.store.get_by_url(POSTER)
    assert row is not None
    target = outside.as_posix() if rel.startswith("C:") else rel
    async with world.store._write_session() as session:  # pyright: ignore[reportPrivateUsage]
        row.file_path = target
        session.add(row)
        await session.commit()
    await world.store.relocate(POSTER, to_discarded=False)

    await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert outside.read_bytes() == b"precious"


@pytest.mark.asyncio(loop_scope="function")
async def test_lineage_rows_of_a_sibling_variant_are_kept(client: AsyncClient, world: _World) -> None:
    lineage = get_lineage_store()
    assert lineage is not None and world.gone.id is not None
    sibling = await world.repo.upsert_metadata(number="ABC-123", variant="2009")
    for meta in (world.gone, sibling):
        await lineage.record_judgment(
            {"number": meta.number, "variant": meta.variant, "metadata_id": meta.id},
            [{"site_key": "dmm", "verdict": "ok"}],
            [{"field": "title", "value_hash": "h", "origin": "scrape", "value": '"t"'}],
            source="test",
        )

    response = await client.delete(f"metadata/{world.gone.id}/discarded-data")

    assert response.status_code == 200, response.text
    assert {r["variant"] for r in await lineage.rows("identity_judgments", current=False)} == {"2009"}


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_cleanup_spares_records_of_a_film_added_after_the_delete(
    client: AsyncClient, world: _World, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    lineage = get_lineage_store()
    assert lineage is not None and world.gone.id is not None

    async def judge(meta: Metadata) -> None:
        await lineage.record_judgment(
            {"number": meta.number, "variant": "", "metadata_id": None},
            [{"site_key": "dmm", "verdict": "ok"}],
            [{"field": "title", "value_hash": f"h{meta.id}", "origin": "scrape", "value": '"t"'}],
            source="test",
        )

    await judge(world.gone)
    await asyncio.sleep(1.1)  # 记录时间只到秒
    with monkeypatch.context() as patch:
        patch.setattr("amane.lineage.store.LineageStore.delete_film_records", _boom)
        assert (await client.delete(f"metadata/{world.gone.id}/discarded-data")).status_code == 200
    again = await world.repo.upsert_metadata(number="ABC-123")  # 同号又入库
    await judge(again)
    total = len(await lineage.rows("identity_judgments", current=False))

    runtime = app.state.runtime
    await finish_pending_deletes(world.repo, world.store, DeleteStores(runtime.lineage_store, runtime.sources_store))

    left = await lineage.rows("identity_judgments", current=False)
    assert 0 < len(left) < total
    assert not (world.store.data_dir / PENDING_FILE).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_broken_pending_file_is_set_aside(client: AsyncClient, world: _World, app) -> None:
    path = world.store.data_dir / PENDING_FILE
    path.write_text("{not json", encoding="utf-8")
    runtime = app.state.runtime

    await finish_pending_deletes(world.repo, world.store, DeleteStores(runtime.lineage_store, runtime.sources_store))

    assert not path.exists()
    assert [p.read_text(encoding="utf-8") for p in path.parent.glob(f"{PENDING_FILE}.broken-*")] == ["{not json"]


@pytest.mark.asyncio(loop_scope="function")
async def test_resource_fetches_referenced_by_hash_elsewhere_are_kept(client: AsyncClient, app) -> None:
    store = app.state.runtime.sources_store
    conn = await store.connection()
    async with store.write_lock:
        for url in ("https://i/shared.jpg", "https://i/own.jpg"):
            await conn.execute(
                "INSERT INTO resource_fetches (created_at, code_version, source, subject_kind, subject_key, metadata_id, "
                "url, fetched_at, outcome) VALUES ('2026-01-01', 'v', 't', 'movie', 'ABC-1', 1, ?, '2026-01-01', 'ok')",
                (url,),
            )
        await conn.commit()
    used = {f"/api/resources/{ResourceStore.url_hash('https://i/shared.jpg')}"}

    await delete_film_sources(store, [(1, "ABC-1")], numbers_with_siblings=(), urls_still_used=used, lineage_shas=())

    async with conn.execute("SELECT url FROM resource_fetches") as cur:
        assert [r[0] async for r in cur] == ["https://i/shared.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_leaves_held_entries_pending(
    client: AsyncClient, world: _World, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.gone.id is not None
    with monkeypatch.context() as patch:
        patch.setattr("amane.lineage.store.LineageStore.delete_film_records", _boom)
        response = await client.delete(f"metadata/{world.gone.id}/discarded-data")
    assert response.status_code == 200 and response.json()["lineage_error"]
    pending = world.store.data_dir / PENDING_FILE
    before = pending.read_text(encoding="utf-8")
    await world.repo.add_processing_holds([HoldEntry(world.gone.number, HoldReason.OTHER)], initialize=True)

    runtime = app.state.runtime
    stores = DeleteStores(runtime.lineage_store, runtime.sources_store)
    await finish_pending_deletes(world.repo, world.store, stores)
    assert pending.read_text(encoding="utf-8") == before

    hold = (await world.repo.list_processing_holds())[0]
    assert hold.id is not None
    await world.repo.release_processing_hold(hold.id, "x")
    await finish_pending_deletes(world.repo, world.store, stores)
    assert not pending.exists()
