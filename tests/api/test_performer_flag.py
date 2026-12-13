"""变性/伪娘类演员标记的接口: 手动同步入队、状态、列表筛选参数与响应字段."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.performer_flag.store import ListStore

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_sync_enqueues_one_task_and_rejects_a_second(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    first = await client.post("performer-flag/sync")
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type == TaskType.PERFORMER_FLAG_SYNC
    assert (await client.post("performer-flag/sync")).status_code == 409


async def test_sync_refused_when_disabled(client: AsyncClient, stop_worker: None) -> None:
    patched = await client.patch("config", json={"performer_flag": {"enabled": False}})
    assert patched.status_code == 200
    assert (await client.post("performer-flag/sync")).status_code == 409


async def test_status_reports_counts_without_lists(client: AsyncClient) -> None:
    body = (await client.get("performer-flag/status")).json()
    assert body["enabled"] is True
    assert body["movie_flags"] == {} and body["actor_flags"] == {}


async def test_list_filter_and_response_carry_the_flag(client: AsyncClient, app, repo: Repository) -> None:
    await repo.upsert_metadata("DMM-001", raw={"dmm": {"actors": [], "tags": ["ニューハーフ"]}})
    await repo.upsert_metadata("PLAIN-001")
    from amane.performer_flag.service import recompute

    store = ListStore(app.state.runtime.config.cold.data_dir / "performer-lists.db")
    try:
        await recompute(repo, store)
    finally:
        await store.close()

    everything = (await client.get("metadata")).json()
    flagged = {item["number"]: item["performer_flag"] for item in everything["items"]}
    assert flagged["PLAIN-001"] is None
    assert flagged["DMM-001"]["level"] == "confirmed"
    assert flagged["DMM-001"]["categories"] == ["newhalf"]
    assert flagged["DMM-001"]["evidence"][0]["kind"] == "dmm_category"

    only = (await client.get("metadata", params={"performer_flag": "confirmed"})).json()
    assert [i["number"] for i in only["items"]] == ["DMM-001"]
    none = (await client.get("metadata", params={"performer_category": "otokonoko"})).json()
    assert none["items"] == []
    both = (await client.get("metadata", params={"performer_flag": "any", "performer_category": "newhalf"})).json()
    assert [i["number"] for i in both["items"]] == ["DMM-001"]
    assert (await client.get("metadata", params={"performer_flag": "bogus"})).status_code == 422

    detail = (await client.get(f"metadata/{only['items'][0]['id']}")).json()
    assert detail["metadata"]["performer_flag"]["level"] == "confirmed"
