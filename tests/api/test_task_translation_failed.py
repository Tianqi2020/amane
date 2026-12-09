"""任务页的翻译失败提示: 列表项标记、按「有翻译失败」筛选、组计数."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.db.models import Task, TaskStatus, TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_FAILED_RESULT = {
    "type": "scrape",
    "field_sources": {},
    "failed_sites": [],
    "translation_failed": ["title", "plot"],
    "translation_failures": [{"field": "title", "kind": "unreachable", "count": 1}],
}
_CLEAN_RESULT = {"type": "scrape", "field_sources": {}, "failed_sites": []}


async def _done_scrape(repo: Repository, number: str, result: dict) -> int:
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": number})
    assert task.id is not None
    async with repo._write_session() as session:
        await session.exec(
            update(Task).where(col(Task.id) == task.id).values(status=TaskStatus.DONE, result=result)  # type: ignore[arg-type]
        )
        await session.commit()
    return task.id


async def test_list_flags_and_filters_translation_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    bad = await _done_scrape(repo, "AAA-001", _FAILED_RESULT)
    good = await _done_scrape(repo, "AAA-002", _CLEAN_RESULT)

    everything = (await client.get("tasks")).json()["items"]
    flags = {item["id"]: item["translation_failed"] for item in everything}
    assert flags[bad] is True and flags[good] is False

    filtered = (await client.get("tasks", params={"translation_failed": True})).json()
    assert [item["id"] for item in filtered["items"]] == [bad]
    assert filtered["total"] == 1


async def test_detail_result_lists_failure_fields_and_reasons(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    bad = await _done_scrape(repo, "AAA-003", _FAILED_RESULT)
    body = (await client.get(f"tasks/{bad}")).json()
    assert body["translation_failed"] is True
    assert body["result"]["translation_failed"] == ["title", "plot"]
    assert body["result"]["translation_failures"] == [{"field": "title", "kind": "unreachable", "count": 1}]


async def test_group_counts_and_filters_translation_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    bad = await _done_scrape(repo, "AAA-004", _FAILED_RESULT)
    await _done_scrape(repo, "AAA-005", _CLEAN_RESULT)
    task = await repo.get_task(bad)
    assert task is not None and task.group_id is not None

    group = (await client.get(f"task-groups/{task.group_id}")).json()
    assert group["translation_failed"] == 1

    listed = (await client.get("task-groups")).json()["items"]
    assert [g["translation_failed"] for g in listed if g["id"] == task.group_id] == [1]

    rows = (await client.get(f"task-groups/{task.group_id}/tasks", params={"translation_failed": True})).json()
    assert [item["id"] for item in rows["items"]] == [bad]
    assert rows["total"] == 1


async def test_descendant_counts_for_chain_roots(repo: Repository, stop_worker: None) -> None:
    parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
    claimed = await repo.claim_next_task()
    assert claimed is not None and parent.id is not None
    kids = await repo.complete_task_with_followups(
        parent.id,
        result={},
        followups=[(f"scrape:{i}", TaskType.SCRAPE, {"number": f"N-{i}"}, 0) for i in range(2)],
    )
    async with repo._write_session() as session:
        await session.exec(
            update(Task).where(col(Task.id) == kids[0].id).values(status=TaskStatus.DONE, result=_FAILED_RESULT)  # type: ignore[arg-type]
        )
        await session.commit()
    assert await repo.translation_failed_descendant_counts([parent.id]) == {parent.id: 1}
    roots = await repo.list_tasks(roots_only=True, translation_failed=True)
    assert [t.id for t in roots] == [parent.id]
    assert await repo.count_tasks(roots_only=True, translation_failed=True) == 1


async def _group_of(repo: Repository, task_id: int) -> int:
    task = await repo.get_task(task_id)
    assert task is not None and task.group_id is not None
    return task.group_id


async def _group_count(client: AsyncClient, group_id: int) -> int:
    return (await client.get(f"task-groups/{group_id}")).json()["translation_failed"]


async def test_later_clean_scrape_clears_badge(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    first = await _done_scrape(repo, "BBB-001", {**_FAILED_RESULT, "metadata_id": 501})
    gid = await _group_of(repo, first)
    assert await _group_count(client, gid) == 1
    # 重新翻译 / 重刮补译成功: 同一影片之后有完成的、没有失败字段的刮削
    await _done_scrape(repo, "BBB-001", {**_CLEAN_RESULT, "metadata_id": 501})
    assert await _group_count(client, gid) == 0
    rows = (await client.get(f"task-groups/{gid}/tasks", params={"translation_failed": True})).json()
    assert rows["items"] == []


async def test_repeated_failures_count_once(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    failed = {**_FAILED_RESULT, "metadata_id": 502}
    first = await _done_scrape(repo, "BBB-002", failed)
    second = await _done_scrape(repo, "BBB-002", failed)
    gid = await _group_of(repo, first)
    assert await _group_of(repo, second) == gid
    await _done_scrape(repo, "BBB-003", {**_CLEAN_RESULT, "metadata_id": 503})  # 别的影片不影响
    assert await _group_count(client, gid) == 1
    rows = (await client.get(f"task-groups/{gid}/tasks", params={"translation_failed": True})).json()
    assert [item["id"] for item in rows["items"]] == [second]


async def test_later_unfinished_scrape_does_not_clear(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    first = await _done_scrape(repo, "BBB-004", {**_FAILED_RESULT, "metadata_id": 504})
    await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "BBB-004"})  # 排队中, 还没结果
    assert await _group_count(client, await _group_of(repo, first)) == 1
