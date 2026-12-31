"""POST /maintenance/orphans: dry_run 默认只读, 删除时队列忙则 409."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from httpx2 import AsyncClient
from sqlalchemy import update
from sqlmodel import col

from amane.api.routes import maintenance
from amane.db.models import Actor, ActorSiteRetry, Tag, Task, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.net.anon_wall import anon_walls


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


@pytest.mark.parametrize("task_type", [TaskType.SCRAPE, TaskType.CLEANUP])
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.asyncio(loop_scope="function")
async def test_busy_conflict_any_active_task(
    client: AsyncClient, repo: Repository, stop_worker: None, task_type: TaskType, running: bool
) -> None:
    await _add_tags(repo, "孤一")
    payload: dict[str, object] = {"number": "AAA-001"} if task_type is TaskType.SCRAPE else {"x": 1}
    task = await repo.create_task(task_type, payload)
    if running:
        async with repo._session() as session:
            await session.exec(update(Task).where(col(Task.id) == task.id).values(status=TaskStatus.RUNNING))
            await session.commit()
    refused = await client.post("maintenance/orphans", json={"dry_run": False})
    assert refused.status_code == 409
    assert (await client.post("maintenance/orphans")).status_code == 200  # dry_run 不受限
    assert _by_kind((await client.post("maintenance/orphans")).json())["tag"]["total"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_backs_up_first_and_reports_scan(
    client: AsyncClient, repo: Repository, stop_worker: None, app
) -> None:
    await _add_tags(repo, "孤一")
    listed = (await client.post("maintenance/orphans", json={"kinds": ["tag"]})).json()
    assert (await client.post("maintenance/orphans", json={"dry_run": False, "kinds": ["tag"]})).status_code == 422
    done = await client.post("maintenance/orphans", json={"dry_run": False, "kinds": ["tag"], "seen": listed["seen"]})
    assert done.status_code == 200
    body = done.json()
    assert body["deleted_total"] == 1
    assert [i["name"] for i in _by_kind(body)["tag"]["items"]] == ["孤一"]
    assert _by_kind(body)["tag"]["deleted"] == 1
    backup = Path(body["backup"])
    assert backup.is_file() and backup.parent.name == "backups" and "orphans" in backup.name
    # 备份是删除前的快照: 里面还有那个标签.
    conn = sqlite3.connect(backup)
    try:
        assert conn.execute("select count(*) from tags where name = '孤一'").fetchone() == (1,)
    finally:
        conn.close()
    after = await client.post("maintenance/orphans", json={"kinds": ["tag"]})
    assert after.json()["kinds"][0]["total"] == 0
    # 进了修改记录, 可放回
    [record] = (await client.get("undo", params={"kind": "orphan_cleanup"})).json()["items"]
    assert record["title"] == "清掉空条目: 标签 孤一"
    restored = await client.post(f"undo/{record['id']}/restore")
    assert restored.status_code == 200 and restored.json()["restored"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_backup_failure_prevents_delete(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add_tags(repo, "孤一")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(maintenance, "backup_sqlite_database", boom)
    seen = (await client.post("maintenance/orphans")).json()["seen"]
    resp = await client.post("maintenance/orphans", json={"dry_run": False, "seen": seen})
    assert resp.status_code == 500
    assert _by_kind((await client.post("maintenance/orphans")).json())["tag"]["total"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_user_tag_kind_is_rejected(client: AsyncClient) -> None:
    assert (await client.post("maintenance/orphans", json={"kinds": ["user_tag"]})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_temporarily_blocked_site_still_counts_as_awaiting_retry(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 站只是临时发不出请求 (登录墙冷却): 等它重试的演员照留."""
    raw = {"javdb": {"_stale": {"reason": "timeout", "tried_at": "2026-01-01T00:00:00+00:00"}}}
    async with repo._write_session() as session:
        session.add(Actor(id=7, name="逢見リカ", raw=raw))
        session.add(ActorSiteRetry(actor_id=7, site="javdb", retries=1))
        await session.commit()
    anon_walls().reset()
    anon_walls().configure(1, 10)
    try:
        anon_walls().note_wall("javdb")
        resp = await client.post("maintenance/orphans", json={"kinds": ["actor"]})
    finally:
        anon_walls().reset()
        anon_walls().configure(3, 30)
    assert resp.status_code == 200
    assert resp.json()["kinds"][0]["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_refused_when_the_preview_is_stale(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 预演之后又多了孤儿: 什么都不删."""
    await _add_tags(repo, "孤一")
    seen = (await client.post("maintenance/orphans", json={"kinds": ["tag"]})).json()["seen"]
    await _add_tags(repo, "孤二")
    got = await client.post("maintenance/orphans", json={"dry_run": False, "kinds": ["tag"], "seen": seen})
    assert got.status_code == 409
    assert _by_kind((await client.post("maintenance/orphans")).json())["tag"]["total"] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_rolls_back_when_the_set_changes_inside_the_transaction(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 过了前置核对之后又多出孤条目: 事务内复核不符, 一条也不删."""
    await _add_tags(repo, "孤一")
    seen = (await client.post("maintenance/orphans", json={"kinds": ["tag"]})).json()["seen"]
    real = repo.delete_orphan_facets

    async def late(*args: Any, **kwargs: Any) -> Any:
        await _add_tags(repo, "新孤")
        return await real(*args, **kwargs)

    monkeypatch.setattr(repo, "delete_orphan_facets", late)
    got = await client.post("maintenance/orphans", json={"dry_run": False, "kinds": ["tag"], "seen": seen})
    assert got.status_code == 409
    assert _by_kind((await client.post("maintenance/orphans")).json())["tag"]["total"] == 2
