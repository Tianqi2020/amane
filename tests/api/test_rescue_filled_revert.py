"""``POST /api/maintenance/rescue-filled/revert``: 把自动结案 (filled_elsewhere) 的兜底失败行恢复成未解决."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.repos.rescue_failures import RescueOutcome
from amane.handlers.rescue_failures import resolve_filled_elsewhere

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_revert_reopens_filled_elsewhere_rows(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    meta = await repo.upsert_metadata("REV-001", plot="有简介")
    assert meta.id is not None
    await repo.record_rescue_outcomes(
        meta.id, None, [RescueOutcome("javlibrary", "failed", "fetch_timeout", ("plot",))], fault_threshold=99
    )
    assert await resolve_filled_elsewhere(repo, HotSettings()) == 1
    assert await repo.unresolved_rescue_failures() == []
    assert (await client.post("maintenance/rescue-filled/revert")).status_code == 422
    listed = (await client.get("maintenance/rescue-filled")).json()
    assert listed["count"] == 1
    stale = await client.post("maintenance/rescue-filled/revert", json={"seen": "old"})
    assert stale.status_code == 409
    resp = await client.post("maintenance/rescue-filled/revert", json={"seen": listed["seen"]})
    assert resp.status_code == 200 and resp.json() == {"reopened": 1}
    assert len(await repo.unresolved_rescue_failures()) == 1
    seen = (await client.get("maintenance/rescue-filled")).json()["seen"]
    assert (await client.post("maintenance/rescue-filled/revert", json={"seen": seen})).json() == {"reopened": 0}
