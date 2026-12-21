"""(fork) 钥匙表接口: 不返回密码与指纹; 在用或还有包用的钥匙不能删."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import delete

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import DiscardPack

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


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
