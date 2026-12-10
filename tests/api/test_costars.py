"""共演处置记录 (第二层): 刮削写入并整组替换, 接口列出, 撤回后重刮不再补 (台账 Q142)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


def _entry(name: str, status: str, reason: str | None = None) -> dict:
    return {
        "name": name,
        "status": status,
        "reason": reason,
        "sources": ["javdb", "avbase"],
        "groups": ["javdb", "avbase"],
        "written": {"javdb": name, "avbase": name},
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_records_replace_per_scrape_and_revoked_rows_stay(repo: Repository, client: AsyncClient) -> None:
    meta = await repo.upsert_metadata(number="ABC-123", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲", "adopted"), _entry("乙", "pending", "single_source")])
    listed = (await client.get(f"metadata/{meta.id}/costars")).json()["items"]
    assert [(i["name"], i["status"], i["reason"]) for i in listed] == [
        ("乙", "pending", "single_source"),
        ("甲", "adopted", None),
    ]

    revoked = await client.post(f"metadata/{meta.id}/costars/revoke", json={"name": "甲"})
    assert revoked.status_code == 200
    assert {i["name"]: i["status"] for i in revoked.json()["items"]} == {"甲": "revoked", "乙": "pending"}
    assert await repo.revoked_costar_names(meta.id) == ["甲"]

    # 重刮: 整组替换, 撤回过的行保留且同名新行不再写.
    await repo.replace_costar_records(meta.id, [_entry("甲", "adopted"), _entry("丙", "adopted")])
    after = {i["name"]: i["status"] for i in (await client.get(f"metadata/{meta.id}/costars")).json()["items"]}
    assert after == {"甲": "revoked", "丙": "adopted"}

    assert (await client.post(f"metadata/{meta.id}/costars/revoke", json={"name": "无此人"})).status_code == 404
    assert (await client.get("metadata/99999/costars")).status_code == 404
