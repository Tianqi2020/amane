"""(fork) 「暂时找不到」接口: 记录、手动再试、总数."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_source_gap_endpoints(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-123", title="t", release="2020-01-01", raw={"dmm": {"title": "t"}})
    base = f"metadata/{meta.id}/source-gaps"

    found = await client.get(base)
    assert found.status_code == 200 and isinstance(found.json()["items"], list)
    assert (await client.get("metadata/999999/source-gaps")).status_code == 404

    retried = await client.post(f"{base}/retry", json={})
    assert retried.status_code == 200
    estimate = await client.post("online-backfill/nosource/retry", json={"dry_run": True})
    assert estimate.status_code == 200 and "films" in estimate.json()
    scan = await client.post("online-backfill/nosource/rescan")
    assert scan.status_code == 200 and scan.json()["task_id"]
    status = await client.get("online-backfill")
    assert status.json()["nosource"] is not None
