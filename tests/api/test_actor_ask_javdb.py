"""javdb 按需: 只有单个演员页的手动重刮才问 javdb, 批量提交默认不问."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository


async def _actor_id(client: AsyncClient, repo: Repository, name: str = "Taro") -> int:
    await repo.upsert_metadata(number=f"T-{name}", actors=[name])
    actors = (await client.get("facets/actor")).json()["items"]
    return next(a["id"] for a in actors if a["name"] == name)


async def _payload_of(client: AsyncClient, body: dict[str, object]) -> dict[str, object]:
    resp = await client.post("tasks/batch/submit", json={"submissions": [body]})
    assert resp.status_code == 202
    (task_id,) = resp.json()["task_ids"]
    return (await client.get(f"tasks/{task_id}")).json()["payload"]


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_submit_does_not_ask_javdb_unless_the_actor_page_says_so(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    actor_id = await _actor_id(client, repo)
    assert (await _payload_of(client, {"type": "actor_scrape", "actor_id": actor_id}))["ask_javdb"] is False
    other = await _actor_id(client, repo, "Hanako")  # 同一演员已有排队任务时会合并, 换一个演员
    asked = await _payload_of(client, {"type": "actor_scrape", "actor_id": other, "ask_javdb": True})
    assert asked["ask_javdb"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_single_actor_scrape_endpoint_asks_javdb(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    actor_id = await _actor_id(client, repo)
    resp = await client.post(f"actors/{actor_id}/scrape")
    assert resp.status_code == 202
    assert (await client.get(f"tasks/{resp.json()['id']}")).json()["payload"]["ask_javdb"] is True
