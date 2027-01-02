"""(fork) 钥匙表接口: 不返回密码与指纹; 在用或还有包用的钥匙不能删."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import delete

from amane.api.routes import discard_keys
from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import DiscardPack
from amane.enums import TaskType
from amane.handlers import DiscardDataPackPayload, DiscardRestorePayload
from tests.handlers.test_discard import _make  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient
    from pydantic import BaseModel

    from amane.db.repository import Repository
    from amane.handlers.protocol import TaskResult


@pytest.mark.asyncio(loop_scope="function")
async def test_key_list_and_delete(client: AsyncClient, repo: Repository) -> None:
    assert (await client.patch("config", json={"discard": {"password": "FAKE-OLD"}})).status_code == 200
    assert (
        await client.patch("config", json={"discard": {"password": "FAKE-NEW", "data_password": "FAKE-D"}})
    ).status_code == 200
    listed = await client.get("discard/keys")
    assert listed.status_code == 200 and "FAKE" not in listed.text and "pbkdf2" not in listed.text
    items = listed.json()["items"]
    assert len(items) == 3
    current = {kind: item["id"] for item in items for kind in item["current_for"]}
    old = next(item["id"] for item in items if not item["current_for"])
    meta = await repo.upsert_metadata(number="GONE-1")
    assert meta.id is not None
    record = DiscardRecord(
        archives=[
            DiscardedArchive(
                library_id=1, archive_path="x.rar", video=DiscardedMember(path="v", size=1), password_id="p", key_id=old
            )
        ]
    )
    await repo.apply_metadata_discard(meta.id, record, [])

    detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]["discard"]["archives"][0]
    assert detail["key_id"] == old and "password_id" not in detail  # 指纹不出接口

    again = {i["id"]: i for i in (await client.get("discard/keys")).json()["items"]}
    assert again[old]["packs"] == 1 and again[old]["pack_kinds"] == ["video"]
    assert (await client.delete(f"discard/keys/{old}")).status_code == 409  # 有包在用
    assert (await client.delete(f"discard/keys/{current['video']}")).status_code == 409  # 现在在用
    assert (await client.delete("discard/keys/nope")).status_code == 404

    await repo.clear_metadata_discard(meta.id)
    assert (await client.delete(f"discard/keys/{old}")).status_code == 409  # 撤销后包还在, 仍不能删
    unused = current["data"]  # 换掉数据包密码后, 这把没有任何包用过
    assert (await client.patch("config", json={"discard": {"data_password": "FAKE-E"}})).status_code == 200

    deleted = await client.delete(f"discard/keys/{unused}")

    assert deleted.status_code == 204, deleted.text
    assert unused not in {i["id"] for i in (await client.get("discard/keys")).json()["items"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_key_stays_protected_after_discarded_data_is_deleted(client: AsyncClient, repo: Repository) -> None:
    """115 上的包还在: 删掉弃置片数据后, 包登记保留, 它用过的钥匙仍不能删."""
    assert (await client.patch("config", json={"discard": {"password": "FAKE-OLD"}})).status_code == 200
    old = (await client.get("discard/keys")).json()["items"][0]["id"]
    assert (await client.patch("config", json={"discard": {"password": "FAKE-NEW"}})).status_code == 200
    meta = await repo.upsert_metadata(number="GONE-2")
    assert meta.id is not None
    record = DiscardRecord(
        archives=[
            DiscardedArchive(
                library_id=1, archive_path="y.rar", video=DiscardedMember(path="v", size=1), password_id="p", key_id=old
            )
        ]
    )
    await repo.apply_metadata_discard(meta.id, record, [])

    assert [d.number for d in await repo.delete_discarded_metadata(meta.id)] == ["GONE-2"]

    item = next(i for i in (await client.get("discard/keys")).json()["items"] if i["id"] == old)
    assert item["packs"] == 1 and item["pack_kinds"] == ["video"]
    assert (await client.delete(f"discard/keys/{old}")).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_pack_registry_backfill_is_repeatable(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="GONE-3", variant="2009")
    assert meta.id is not None
    record = DiscardRecord(
        archives=[
            DiscardedArchive(
                library_id=1,
                archive_path="z.rar",
                video=DiscardedMember(path="v", size=1),
                data_path="z.data",
                data_password_id="fp",
                data_key_id="k1",
                internal_path="z.internal",
            )
        ]
    )
    await repo.apply_metadata_discard(meta.id, record, [])
    async with repo._write_session() as session:  # pyright: ignore[reportPrivateUsage]  # 存量: 有弃置记录、没有登记
        await session.exec(delete(DiscardPack))
        await session.commit()

    await repo.sync_discard_packs()
    first = [p.model_dump() for p in await repo.list_discard_packs()]
    await repo.sync_discard_packs()

    assert [p.model_dump() for p in await repo.list_discard_packs()] == first
    assert sorted((p["number"], p["variant"], p["kind"], p["path"], p["key_id"], p["password_id"]) for p in first) == [
        ("GONE-3", "2009", "data", "z.data", "k1", "fp"),
        ("GONE-3", "2009", "internal", "z.internal", None, None),
        ("GONE-3", "2009", "video", "z.rar", None, None),
    ]


def _record(path: str, key_id: str, fingerprint: str) -> DiscardRecord:
    video = DiscardedMember(path="v", size=1)
    return DiscardRecord(
        archives=[
            DiscardedArchive(library_id=1, archive_path=path, video=video, password_id=fingerprint, key_id=key_id)
        ]
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_rewriting_a_path_keeps_the_replaced_row(repo: Repository) -> None:
    """同一路径用新钥匙重写: 旧包可能已上传到 115, 旧行标「已被替换」, 旧钥匙仍算在用."""
    meta = await repo.upsert_metadata(number="GONE-4")
    assert meta.id is not None
    await repo.apply_metadata_discard(meta.id, _record("same.rar", "k1", "fp1"), [])
    await repo.clear_metadata_discard(meta.id)

    await repo.apply_metadata_discard(meta.id, _record("same.rar", "k2", "fp2"), [])
    await repo.sync_discard_packs()

    rows = await repo.list_discard_packs()
    assert sorted((p.key_id, p.state) for p in rows) == [("k1", "replaced"), ("k2", "active")]


@pytest.mark.asyncio(loop_scope="function")
async def test_keys_cannot_be_deleted_while_packing_tasks_are_pending(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    assert (await client.patch("config", json={"discard": {"password": "FAKE-OLD"}})).status_code == 200
    old = (await client.get("discard/keys")).json()["items"][0]["id"]
    assert (await client.patch("config", json={"discard": {"password": "FAKE-NEW"}})).status_code == 200
    await repo.create_task(task_type=TaskType.DISCARD_DATA_PACK, payload=DiscardDataPackPayload())

    assert (await client.delete(f"discard/keys/{old}")).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_reservations_hold_a_key_until_released_and_stale_ones_are_dropped(
    repo: Repository, tmp_path: Path
) -> None:
    present = tmp_path / "left.rar"
    present.write_bytes(b"x")
    paths = [str(present), str(tmp_path / "gone.data")]
    await repo.reserve_discard_packs("GONE-5", "", [("video", paths[0], "k1"), ("data", paths[1], "k1")])
    assert [p.state for p in await repo.list_discard_packs()] == ["writing", "writing"]

    await repo.sync_discard_packs()  # 启动时: 文件不在的占位删掉, 还在的保留

    assert [p.path for p in await repo.list_discard_packs()] == [paths[0]]
    await repo.release_discard_packs(paths)
    assert await repo.list_discard_packs() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_follows_key_deletion_and_import_without_restart(
    app: FastAPI,
    client: AsyncClient,
    repo: Repository,
    stop_worker: None,
    tmp_path: Path,
    fake_rar: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(Q610) 删掉钥匙后不重启, 还原用它打的包立刻失败; 导回来后不重启, 还原立刻成功."""
    case = await _make(repo, tmp_path, fake_rar)
    settings = {"rar_path": fake_rar, "archive_root": str(case.root), "recovery_percent": 0, "password": "FAKE-OLD"}
    assert (await client.patch("config", json={"discard": settings})).status_code == 200
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)

    async def run(task_type: TaskType, task_payload: BaseModel) -> TaskResult[Any]:
        handler = app.state.runtime.worker.handler(task_type)  # 取 worker 现在持有的那个
        assert handler is not None
        return await handler.handle(task_payload)

    discarded = await run(TaskType.DISCARD, case.payload())
    assert discarded.success, discarded.error
    [old] = (await client.get("discard/keys")).json()["items"]
    assert (await client.patch("config", json={"discard": {"password": "FAKE-NEW"}})).status_code == 200
    retired = await client.post(f"discard/keys/{old['id']}/retire", json={"all": True, "confirm": old["packs"]})
    assert retired.status_code == 200, retired.text
    assert (await client.delete(f"discard/keys/{old['id']}")).status_code == 204

    refused = await run(TaskType.DISCARD_RESTORE, payload)

    assert not refused.success and "密码已不在设置里" in (refused.error or "")
    assert not case.videos[0].exists()
    exported = [{"id": old["id"], "password": "FAKE-OLD", "added_at": old["added_at"]}]
    monkeypatch.setattr(discard_keys, "read_export", lambda *_: (exported, []))
    imported = await client.post(
        "discard/keys/import", json={"master_key": "FAKE-master-key-0123456789abcdef", "file_base64": "eA=="}
    )
    assert imported.status_code == 200 and imported.json()["keys_added"] == 1, imported.text

    restored = await run(TaskType.DISCARD_RESTORE, payload)

    assert restored.success, restored.error
    assert case.videos[0].exists()
