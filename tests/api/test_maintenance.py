"""POST /maintenance/orphans: dry_run 默认只读, 删除时队列忙则 409."""

import pytest
from httpx2 import AsyncClient

from amane.db.models import Tag, TaskType
from amane.db.repository import Repository


async def _add_tags(repo: Repository, *names: str) -> None:
    async with repo._write_session() as session:
        session.add_all(Tag(name=name) for name in names)
        await session.commit()


def _by_kind(body: dict) -> dict[str, dict]:
    return {item["kind"]: item for item in body["kinds"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_dry_run_is_default_and_does_not_delete(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await _add_tags(repo, "孤一", "孤二")
    resp = await client.post("maintenance/orphans")
    assert resp.status_code == 200
    body = resp.json()
    assert body["dry_run"] is True and body["deleted_total"] == 0
    tags = _by_kind(body)["tag"]
    assert tags["total"] == 2 and tags["deleted"] == 0
    assert sorted(i["name"] for i in tags["items"]) == ["孤一", "孤二"]
    again = await client.post("maintenance/orphans", json={"dry_run": True, "kinds": ["tag"]})
    assert [k["kind"] for k in again.json()["kinds"]] == ["tag"]
    assert again.json()["kinds"][0]["total"] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_and_busy_conflict(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await _add_tags(repo, "孤一")
    busy = await repo.create_task(TaskType.SCRAPE, {"number": "AAA-001"})
    refused = await client.post("maintenance/orphans", json={"dry_run": False})
    assert refused.status_code == 409
    assert (await client.post("maintenance/orphans")).json()["kinds"][0]["total"] >= 0  # dry_run 不受限
    assert busy.id is not None
    await repo.fail_queued_tasks(error="x", task_ids=[busy.id])
    done = await client.post("maintenance/orphans", json={"dry_run": False, "kinds": ["tag"]})
    assert done.status_code == 200
    assert done.json()["deleted_total"] == 1
    assert _by_kind(done.json())["tag"]["deleted"] == 1
    after = await client.post("maintenance/orphans", json={"kinds": ["tag"]})
    assert after.json()["kinds"][0]["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_user_tag_kind_is_rejected(client: AsyncClient) -> None:
    assert (await client.post("maintenance/orphans", json={"kinds": ["user_tag"]})).status_code == 422
