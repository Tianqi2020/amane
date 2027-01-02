"""任务页的翻译失败提示: 列表项标记、按「有翻译失败」筛选、组计数."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.db.models import Task, TaskGroupKind, TaskLink, TaskStatus, TaskType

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


# 回填按「完成时间晚于最近一次回填开始」保留刮削记录: 这里的刮削都在回填开始之前完成, 才算被补进过来源库
_BEFORE_BACKFILL = datetime.now(UTC) - timedelta(hours=1)


async def _done_scrape(repo: Repository, number: str, result: dict) -> int:
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": number})
    assert task.id is not None
    async with repo._write_session() as session:
        await session.exec(
            update(Task)
            .where(col(Task.id) == task.id)
            .values(status=TaskStatus.DONE, result=result, finished_at=_BEFORE_BACKFILL)  # type: ignore[arg-type]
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


async def test_list_counts_translation_failures_below_a_task(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    parent = await _done_scrape(repo, "AAA-006", _CLEAN_RESULT)
    middle = await _done_scrape(repo, "AAA-007", _CLEAN_RESULT)
    bad = await _done_scrape(repo, "AAA-008", _FAILED_RESULT)
    async with repo._write_session() as session:
        session.add(TaskLink(parent_task_id=parent, child_task_id=middle, key="a"))
        session.add(TaskLink(parent_task_id=middle, child_task_id=bad, key="b"))
        await session.commit()

    items = (await client.get("tasks")).json()["items"]
    counts = {item["id"]: item["translation_failed_descendants"] for item in items}
    assert (counts[parent], counts[middle], counts[bad]) == (1, 1, 0)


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
    assert await repo.chain_counts([parent.id]) == {parent.id: (1, 0, 1)}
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


async def test_later_scrape_without_translation_does_not_clear(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    first = await _done_scrape(repo, "BBB-005", {**_FAILED_RESULT, "metadata_id": 505})
    gid = await _group_of(repo, first)
    # 翻译器未启用的刮削没跑翻译, 不算补译
    await _done_scrape(repo, "BBB-005", {**_CLEAN_RESULT, "metadata_id": 505, "translation_ran": False})
    assert await _group_count(client, gid) == 1
    # 之后跑了翻译且成功的才清掉
    await _done_scrape(repo, "BBB-005", {**_CLEAN_RESULT, "metadata_id": 505, "translation_ran": True})
    assert await _group_count(client, gid) == 0


async def test_result_without_metadata_id_still_counts(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    first = await _done_scrape(repo, "BBB-006", _FAILED_RESULT)
    await _done_scrape(repo, "BBB-006", _CLEAN_RESULT)  # 没有 metadata_id, 无法判定覆盖
    assert await _group_count(client, await _group_of(repo, first)) == 1


async def test_only_done_tasks_count(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    done = await _done_scrape(repo, "BBB-007", {**_FAILED_RESULT, "metadata_id": 507})
    failed = await _done_scrape(repo, "BBB-008", {**_FAILED_RESULT, "metadata_id": 508})
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == failed).values(status=TaskStatus.FAILED))  # type: ignore[arg-type]
        await session.commit()
    assert await _group_count(client, await _group_of(repo, done)) == 1


async def test_row_flag_matches_group_count(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    old = await _done_scrape(repo, "BBB-009", {**_FAILED_RESULT, "metadata_id": 509})
    new = await _done_scrape(repo, "BBB-009", {**_CLEAN_RESULT, "metadata_id": 509})
    items = {item["id"]: item for item in (await client.get("tasks")).json()["items"]}
    assert items[old]["translation_failed"] is False  # 已被后来的补译覆盖, 与组徽标同口径
    assert items[new]["translation_failed"] is False
    assert (await client.get(f"tasks/{old}")).json()["translation_failed"] is False


async def test_clause_uses_uncorrelated_subquery(repo: Repository) -> None:
    """子查询必须是不相关的 (整条语句只算一次); 相关子查询在大库上按行重算, 6 万任务时要几分钟."""
    from sqlalchemy import text
    from sqlmodel import select

    from amane.db.repos.tasks import translation_failed_clause

    stmt = select(Task.id).where(translation_failed_clause())
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    async with repo._session() as session:
        rows = (await session.exec(text("EXPLAIN QUERY PLAN " + compiled))).all()  # type: ignore[call-overload]
    plan = " | ".join(str(r) for r in rows)
    assert "CORRELATED" not in plan.upper(), plan


async def test_many_tasks_count_is_fast(repo: Repository) -> None:
    import time

    async with repo._write_session() as session:
        for i in range(3000):
            base = {"type": "scrape", "field_sources": {}, "failed_sites": [], "metadata_id": i % 1000}
            if i % 3 == 0:
                base["translation_failed"] = ["plot"]  # type: ignore[assignment]
            session.add(Task(type=TaskType.SCRAPE, status=TaskStatus.DONE, payload={}, result=base))
        await session.commit()
    t0 = time.monotonic()
    counts = await repo.translation_failed_counts_by_group([1])
    elapsed = time.monotonic() - t0
    assert elapsed < 5, elapsed
    assert isinstance(counts, dict)


async def _backfill_done(repo: Repository) -> None:
    """补全来源库做过了: 刮削类任务不再整体保留, 翻译失败的仍要单独留下 (台账 Q211)."""
    task = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert task.id is not None
    async with repo._write_session() as session:
        await session.exec(
            update(Task).where(col(Task.id) == task.id).values(status=TaskStatus.DONE, started_at=datetime.now(UTC))
        )  # type: ignore[arg-type]
        await session.commit()


async def test_group_clear_keeps_translation_failed_scrapes(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await _backfill_done(repo)
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "")
    bad = await repo.create_task(TaskType.SCRAPE, {"number": "KEEP-001"}, group_id=group.id)
    good = await repo.create_task(TaskType.SCRAPE, {"number": "KEEP-002"}, group_id=group.id)
    assert bad.id is not None and good.id is not None
    for task_id, result in ((bad.id, _FAILED_RESULT), (good.id, _CLEAN_RESULT)):
        async with repo._write_session() as session:
            await session.exec(
                update(Task)
                .where(col(Task.id) == task_id)
                .values(status=TaskStatus.DONE, result=result, finished_at=_BEFORE_BACKFILL)  # type: ignore[arg-type]
            )
            await session.commit()

    res = (await client.post("task-groups/clear", json={"group_ids": [group.id], "include_failed": True})).json()

    assert (res["deleted_tasks"], res["skipped_translation_failed"], res["skipped_status"]) == (1, 1, 0)
    assert res["groups"][0]["skipped_translation_failed"] == 1
    assert await repo.get_task(bad.id) is not None
    assert await repo.get_task(good.id) is None
    assert await repo.get_task_group(group.id or 0) is not None  # 还留着任务, 组行不删


async def test_batch_delete_by_filter_keeps_translation_failed_scrapes(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    await _backfill_done(repo)
    bad = await _done_scrape(repo, "KEEP-003", _FAILED_RESULT)
    good = await _done_scrape(repo, "KEEP-004", _CLEAN_RESULT)

    listed = (await client.get("tasks/batch/scope", params={"action": "delete", "status": "done"})).json()["ids"]
    res = (await client.post("tasks/batch", json={"action": "delete", "status": ["done"], "seen_ids": listed})).json()

    assert res["skipped_translation_failed"] == 1
    assert res["skipped_status"] == 0  # 补全来源库的完成记录跟着清掉, 不再挡下
    assert res["skipped"] == 1
    assert await repo.get_task(bad) is not None
    assert await repo.get_task(good) is None
    # 点名删除是用户手动指认的, 不拦.
    named = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [bad]})).json()
    assert named["affected"] == 1 and named["skipped_translation_failed"] == 0


async def test_translation_failed_scrape_becomes_clearable_once_retranslated(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """同一影片之后又有一次完成且跑过翻译的刮削, 以后一次为准: 旧的失败记录不再算失败, 可以清."""
    await _backfill_done(repo)
    old = await _done_scrape(repo, "KEEP-005", {**_FAILED_RESULT, "metadata_id": 77})
    await _done_scrape(repo, "KEEP-005", {**_CLEAN_RESULT, "metadata_id": 77})

    listed = (await client.get("tasks/batch/scope", params={"action": "delete", "status": "done"})).json()["ids"]
    res = (await client.post("tasks/batch", json={"action": "delete", "status": ["done"], "seen_ids": listed})).json()

    assert res["skipped_translation_failed"] == 0
    assert await repo.get_task(old) is None
