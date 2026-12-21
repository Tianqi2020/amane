"""(fork) 钥匙表接口: 不返回密码与指纹; 在用或还有包用的钥匙不能删."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord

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
    deleted = await client.delete(f"discard/keys/{old}")

    assert deleted.status_code == 204, deleted.text
    assert old not in {i["id"] for i in (await client.get("discard/keys")).json()["items"]}
