"""批量清除任务时暂时保留来源库启用前的刮削类任务记录 (回填要用它的各站 outcomes 补抓取时间); 单条删除不受影响.

没设置来源库 (``sources_runtime`` 为空) 的用例按「全部早于来源库启用」算; ``live_sources`` 的用例有一条实时刮削记录.
"""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlmodel import col

from amane.aggregate.models import SiteObservation
from amane.db.models import RETAINED_TASK_NOTE, Task, TaskGroupKind, TaskStatus, TaskType
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.helpers import finish_task

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _finished(repo: Repository, task_type: TaskType, group_id: int | None = None) -> int:
    task = await repo.create_task(task_type=task_type, payload={}, group_id=group_id)
    assert task.id is not None
    await finish_task(repo, task.id)
    return task.id


async def _listed(client: AsyncClient, action: str, status: str) -> list[int]:
    """(fork) 按筛选批量前先取当时的任务."""
    got = await client.get("tasks/batch/scope", params={"action": action, "status": status})
    return got.json()["ids"]


async def test_group_clear_keeps_scrape_tasks_and_says_so(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    scrape = await _finished(repo, TaskType.SCRAPE, gid)
    actor = await _finished(repo, TaskType.ACTOR_SCRAPE, gid)
    cleanup = await _finished(repo, TaskType.CLEANUP, gid)

    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()

    assert res["deleted_tasks"] == 1
    assert res["skipped_retained"] == 2
    assert res["skipped_status"] == 0
    assert res["note"] == RETAINED_TASK_NOTE
    assert res["groups"][0]["skipped_retained"] == 2
    assert await repo.get_task(cleanup) is None
    assert await repo.get_task(scrape) is not None
    assert await repo.get_task(actor) is not None
    assert await repo.get_task_group(gid) is not None  # 组里还留着任务, 组行不删


async def test_group_clear_with_failed_still_keeps_scrape(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={}, group_id=group.id)
    assert task.id is not None
    await repo.fail_task(task.id, error="boom")
    res = (await client.post("task-groups/clear", json={"group_ids": [group.id], "include_failed": True})).json()
    assert res["deleted_tasks"] == 0
    assert await repo.get_task(task.id) is not None


async def test_batch_delete_by_filter_keeps_scrape(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    scrape = await _finished(repo, TaskType.SCRAPE)
    other = await _finished(repo, TaskType.CLEANUP)

    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()

    assert res["affected"] == 1
    assert res["skipped_retained"] == 1
    assert res["note"] == RETAINED_TASK_NOTE
    assert await repo.get_task(scrape) is not None
    assert await repo.get_task(other) is None


async def test_deleting_by_explicit_id_still_works_for_scrape(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """界面的单条删除按 id 点名走批量接口: 用户手动指认的不拦."""
    scrape = await _finished(repo, TaskType.SCRAPE)
    res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [scrape]})).json()
    assert res["affected"] == 1
    assert res["skipped_retained"] == 0
    assert await repo.get_task(scrape) is None


async def test_nothing_retained_means_no_note(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    other = await _finished(repo, TaskType.CLEANUP)
    res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [other]})).json()
    assert res["affected"] == 1
    assert res["skipped_retained"] == 0
    assert res["note"] is None


async def _parent_with_done_scrape_child(repo: Repository, group_id: int | None = None) -> tuple[int, int]:
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group_id)
    await repo.claim_next_task()
    [child] = await repo.complete_task_with_followups(
        parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "R-1"}, 0)]
    )
    assert child.id is not None and parent.id is not None
    await finish_task(repo, child.id)
    return parent.id, child.id


async def test_batch_parent_kept_for_retained_child_is_not_reported_as_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """父任务因后续刮削任务被保留而留下时, 原因不能写成「后续有失败」."""
    parent, child = await _parent_with_done_scrape_child(repo)
    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()
    assert res["affected"] == 0
    assert res["skipped_retained"] == 1
    assert res["skipped_failed_descendants"] == 0
    assert res["skipped_pending_descendants"] == 0
    assert res["skipped_other_descendants"] == 1
    assert await repo.get_task(parent) is not None
    assert await repo.get_task(child) is not None


async def test_batch_parent_with_failed_child_still_reported_as_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    parent, child = await _parent_with_done_scrape_child(repo)
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == child).values(status=TaskStatus.FAILED, error="boom"))
        await session.commit()
    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()
    assert res["skipped_failed_descendants"] == 1
    assert res["skipped_other_descendants"] == 0
    assert await repo.get_task(parent) is not None


async def test_group_clear_parent_kept_for_retained_child_is_not_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    parent, _child = await _parent_with_done_scrape_child(repo, gid)
    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
    assert res["skipped_failed_descendants"] == 0
    assert res["skipped_pending_descendants"] == 0
    assert res["skipped_retained"] == 1
    assert await repo.get_task(parent) is not None


# --- 补全来源库做过之后不再保留 ---


async def _backfill(repo: Repository, status: str) -> int:
    """造一条指定状态的 SOURCES_BACKFILL 任务: done / failed / running / queued."""
    task = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert task.id is not None
    if status == "done":
        await finish_task(repo, task.id)
    elif status == "failed":
        await repo.fail_task(task.id, error="boom")
    elif status == "running":
        async with repo._session() as session:
            await session.exec(update(Task).where(col(Task.id) == task.id).values(status=TaskStatus.RUNNING))
            await session.commit()
    return task.id


async def test_batch_delete_clears_scrape_and_backfill_after_backfill_done(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    scrape = await _finished(repo, TaskType.SCRAPE)
    actor = await _finished(repo, TaskType.ACTOR_SCRAPE)
    other = await _finished(repo, TaskType.CLEANUP)
    backfill = await _backfill(repo, "done")
    later = await _finished(repo, TaskType.SCRAPE)  # 回填之后才完成的也清: 它已实时写进来源库

    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()

    assert res["affected"] == 5
    assert res["skipped_retained"] == 0
    assert res["skipped"] == 0
    assert res["note"] is None
    for tid in (scrape, actor, other, backfill, later):
        assert await repo.get_task(tid) is None


@pytest.mark.parametrize("status", ["failed", "running", "queued"])
async def test_batch_delete_keeps_scrape_while_backfill_not_done(
    client: AsyncClient, repo: Repository, stop_worker: None, status: str
) -> None:
    scrape = await _finished(repo, TaskType.SCRAPE)
    await _backfill(repo, status)

    seen = await _listed(client, "delete", "done") + await _listed(client, "delete", "failed")
    res = (
        await client.post("tasks/batch", json={"action": "delete", "status": ["done", "failed"], "seen_ids": seen})
    ).json()

    assert res["skipped_retained"] == 1
    assert res["note"] == RETAINED_TASK_NOTE
    assert await repo.get_task(scrape) is not None


async def test_group_clear_clears_scrape_after_backfill_done(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    scrape = await _finished(repo, TaskType.SCRAPE, gid)
    actor = await _finished(repo, TaskType.ACTOR_SCRAPE, gid)
    backfill_task = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={}, group_id=gid)
    assert backfill_task.id is not None
    await finish_task(repo, backfill_task.id)

    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()

    assert res["deleted_tasks"] == 3
    assert res["skipped_retained"] == 0
    assert res["skipped_status"] == 0
    assert res["note"] is None
    for tid in (scrape, actor, backfill_task.id):
        assert await repo.get_task(tid) is None
    assert await repo.get_task_group(gid) is None  # 组清空, 组行也删


async def test_group_clear_keeps_scrape_while_backfill_failed(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id or 0
    scrape = await _finished(repo, TaskType.SCRAPE, gid)
    await _backfill(repo, "failed")

    res = (await client.post("task-groups/clear", json={"group_ids": [gid], "include_failed": True})).json()

    assert res["skipped_retained"] == 1
    assert await repo.get_task(scrape) is not None


async def test_explicit_delete_of_done_backfill_still_works(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    backfill = await _backfill(repo, "done")
    res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": [backfill]})).json()
    assert res["affected"] == 1
    assert await repo.get_task(backfill) is None


@pytest.mark.parametrize(
    ("payload", "advances"),
    [
        ({}, True),
        ({"include_archive": True, "site_keys": [], "metadata_ids": []}, True),
        ({"site_keys": ["local_nfo"]}, False),  # 只补一个站: 没把各站刮削结果补进来源库
        ({"metadata_ids": [3]}, False),
        ({"include_archive": False}, False),  # 没补第 0 期归档
    ],
)
async def test_only_a_full_scope_backfill_advances_the_retention_cutoff(
    repo: Repository, payload: dict[str, object], advances: bool
) -> None:
    task = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload=payload)
    assert task.id is not None
    await finish_task(repo, task.id)
    assert (await repo.last_backfill_started_at() is not None) is advances


# --- 来源库启用之后的刮削记录不保留 ---


@pytest_asyncio.fixture
async def live_sources(tmp_path: Path) -> AsyncGenerator[datetime]:
    """有一条实时刮削快照的来源库; 产出它的启用时刻 (``live_since``)."""
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    observation = SiteObservation("dmm", {"number": "AAA-001", "title": "t"}, None, datetime.now(UTC), [])
    await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[observation], task_id=1)
    live = await store.live_since()
    assert live is not None
    sources_runtime.set_store(store)
    yield live
    sources_runtime.set_store(None)
    await store.close()


async def _finished_at(repo: Repository, task_type: TaskType, started: datetime, group_id: int | None = None) -> int:
    """完成的任务, 开始时间改成 ``started``."""
    task_id = await _finished(repo, task_type, group_id)
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == task_id).values(started_at=started))
        await session.commit()
    return task_id


@pytest.mark.parametrize("by_group", [False, True])
async def test_only_scrapes_started_before_sources_went_live_are_kept(
    client: AsyncClient, repo: Repository, stop_worker: None, live_sources: datetime, by_group: bool
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
    gid = group.id if by_group else None
    before = live_sources - timedelta(hours=1)
    after = live_sources + timedelta(hours=1)
    kept = [
        await _finished_at(repo, TaskType.SCRAPE, before, gid),
        await _finished_at(repo, TaskType.ACTOR_SCRAPE, before, gid),
    ]
    cleared = [
        await _finished_at(repo, TaskType.SCRAPE, after, gid),
        await _finished_at(repo, TaskType.ACTOR_SCRAPE, after, gid),
        await _finished_at(repo, TaskType.SCRAPE, live_sources, gid),  # 恰在启用时刻开始: 已实时记录
    ]

    if by_group:
        res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
        assert res["deleted_tasks"] == len(cleared)
    else:
        res = (
            await client.post(
                "tasks/batch",
                json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
            )
        ).json()
        assert res["affected"] == len(cleared)
    assert res["skipped_retained"] == len(kept)
    assert res["note"] == RETAINED_TASK_NOTE
    for tid in kept:
        assert await repo.get_task(tid) is not None
    for tid in cleared:
        assert await repo.get_task(tid) is None


async def test_backfill_done_clears_scrapes_from_before_sources_went_live(
    client: AsyncClient, repo: Repository, stop_worker: None, live_sources: datetime
) -> None:
    old = await _finished_at(repo, TaskType.SCRAPE, live_sources - timedelta(days=3))
    backfill = await _backfill(repo, "done")

    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()

    assert res["affected"] == 2
    assert res["skipped_retained"] == 0
    assert await repo.get_task(old) is None
    assert await repo.get_task(backfill) is None


async def test_deleting_backfill_record_keeps_pre_live_scrapes_again(
    client: AsyncClient, repo: Repository, stop_worker: None, live_sources: datetime
) -> None:
    """只删回填记录 (按类型筛选) 后, 还在的启用前记录重新被保留 (保守, 再跑一次回填即可)."""
    old = await _finished_at(repo, TaskType.SCRAPE, live_sources - timedelta(days=3))
    await _backfill(repo, "done")
    body = {"action": "delete", "status": ["done"], "type": ["sources_backfill"]}
    scope = await client.get(
        "tasks/batch/scope", params={"action": "delete", "status": "done", "type": "sources_backfill"}
    )
    first = (await client.post("tasks/batch", json=body | {"seen_ids": scope.json()["ids"]})).json()
    assert first["affected"] == 1

    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()

    assert res["affected"] == 0
    assert res["skipped_retained"] == 1
    assert await repo.get_task(old) is not None


async def test_batch_delete_note_mentions_queued_followups(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 记录因还有排队中的跟进任务而留下时, 说明里要写出来."""
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    await repo.claim_next_task()
    await repo.complete_task_with_followups(parent.id or 0, None, [("k", TaskType.CLEANUP, {}, 0)])

    res = (
        await client.post(
            "tasks/batch",
            json={"action": "delete", "status": ["done"], "seen_ids": await _listed(client, "delete", "done")},
        )
    ).json()

    assert res["skipped_pending_descendants"] == 1
    assert "排队中" in res["note"] and "跟进任务" in res["note"]
