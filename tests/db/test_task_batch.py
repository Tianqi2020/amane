"""execute_task_batch / cleanup_task_artifacts: 不经 FastAPI lifespan."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.api.models.tasks import TaskBatchAction
from amane.api.support.task_batch import cleanup_task_artifacts, execute_task_batch
from amane.db.models import (
    RESULT_ERROR_KIND_KEY,
    RESULT_RETRIED_BY_KEY,
    Task,
    TaskGroupKind,
    TaskLink,
    TaskStatus,
    TaskType,
)
from amane.observability import task_dir_for
from amane.scheduler.worker import CANCEL_ERROR
from tests.helpers import finish_task

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _cancel(*, ok: bool = True) -> Callable[[int], Awaitable[bool]]:
    async def cancel(task_id: int) -> bool:
        return ok

    return cancel


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_task_artifacts_removes_task_dir(repo: Repository, tmp_path: Path) -> None:
    t = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert t.id is not None
    task_dir = task_dir_for(tmp_path, t.id)
    (task_dir / "http").mkdir(parents=True)
    (task_dir / "task.log").write_text('{"event": "x"}\n', encoding="utf-8")
    cleanup_task_artifacts(t, tmp_path)
    assert not task_dir.exists()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("retain_nothing")
async def test_batch_delete_counts_and_skips_active_chain(repo: Repository, tmp_path: Path) -> None:
    ids: list[int] = []
    for _ in range(3):
        t = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
        assert t.id is not None
        await finish_task(repo, t.id)
        ids.append(t.id)
    other = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert other.id is not None
    await finish_task(repo, other.id)
    queued = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert queued.id is not None
    body = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[*ids, queued.id, 999_999],
        statuses=None,
        task_types=None,
    )
    assert body.affected == 3
    assert body.skipped == 1
    assert body.missing == 1
    for tid in ids:
        assert await repo.get_task(tid) is None
    assert await repo.get_task(queued.id) is not None
    leftover = await repo.get_task(queued.id)
    assert leftover is not None
    assert await repo.get_task(other.id) is not None  # 名单外的不动
    assert await repo.delete_tasks([other.id]) == 1
    await repo.fail_task(queued.id, error="drain")
    assert await repo.delete_tasks([queued.id]) == 1

    parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
    assert parent.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == parent.id
    assert claimed.id is not None
    await repo.complete_task_with_followups(
        claimed.id, result={}, followups=[("scrape:1", TaskType.SCRAPE, {"number": "LIVE"}, 0)]
    )
    lone = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert lone.id is not None
    await finish_task(repo, lone.id)
    filtered = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert filtered.affected == 1
    assert filtered.skipped >= 1
    assert await repo.get_task(lone.id) is None
    assert await repo.get_task(parent.id) is not None

    scrape = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    refresh = await repo.create_task(task_type=TaskType.REFRESH, payload={})
    assert scrape.id is not None and refresh.id is not None
    await finish_task(repo, scrape.id)
    await finish_task(repo, refresh.id)
    by_type = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=None,
        task_types=[TaskType.SCRAPE],
    )
    assert by_type.affected == 1
    assert await repo.get_task(scrape.id) is None
    assert await repo.get_task(refresh.id) is not None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("retain_nothing")
async def test_batch_delete_mixed_tree_keeps_failed_under_root(repo: Repository, tmp_path: Path) -> None:
    """按 status=done 清除时保留混合树的链根; 失败子仍挂在父下, 父日志不被删除."""
    parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
    assert parent.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == parent.id
    assert claimed.id is not None
    children = await repo.complete_task_with_followups(
        claimed.id,
        result={},
        followups=[
            ("scrape:ok", TaskType.SCRAPE, {"number": "OK"}, 0),
            ("scrape:bad", TaskType.SCRAPE, {"number": "BAD"}, 0),
        ],
    )
    done_child, failed_child = children
    assert done_child.id is not None and failed_child.id is not None
    await finish_task(repo, done_child.id)
    await repo.fail_task(failed_child.id, error="boom")

    parent_dir = task_dir_for(tmp_path, parent.id)
    parent_dir.mkdir(parents=True)
    (parent_dir / "task.log").write_text('{"event": "parent"}\n', encoding="utf-8")

    cleared_done = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert cleared_done.affected == 1
    assert await repo.get_task(done_child.id) is None
    assert await repo.get_task(parent.id) is not None
    assert await repo.get_task(failed_child.id) is not None
    assert (parent_dir / "task.log").is_file()
    listed = await repo.list_tasks(statuses=[TaskStatus.FAILED], roots_only=True)
    assert parent.id in {t.id for t in listed}

    cleared_failed = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.FAILED],
        task_types=None,
    )
    assert cleared_failed.affected == 1
    assert await repo.get_task(failed_child.id) is None
    assert await repo.get_task(parent.id) is not None

    cleared_empty = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert cleared_empty.affected == 1
    assert await repo.get_task(parent.id) is None
    assert not parent_dir.exists()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("retain_nothing")
async def test_batch_cancel_queued_running_and_filter(repo: Repository, tmp_path: Path) -> None:
    queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert queued.id is not None
    cancelled = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[queued.id],
        statuses=None,
        task_types=None,
    )
    assert cancelled.affected == 1
    updated = await repo.get_task(queued.id)
    assert updated is not None
    assert updated.status == TaskStatus.FAILED
    assert updated.error == CANCEL_ERROR

    done = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert done.id is not None
    await finish_task(repo, done.id)
    skip = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[done.id],
        statuses=None,
        task_types=None,
    )
    assert skip.model_dump() == {
        "affected": 0,
        "skipped": 1,
        "skipped_status": 1,
        "skipped_pending_descendants": 0,
        "skipped_failed_descendants": 0,
        "skipped_translation_failed": 0,
        "skipped_other_descendants": 0,
        "skipped_retained": 0,
        "skipped_permanent": 0,  # (fork)
        "skipped_unreviewed": 0,  # (fork, R-94)
        "note": None,
        "missing": 0,
        "submitted": 0,
        "task_ids": [],
    }

    missing = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[9999],
        statuses=None,
        task_types=None,
    )
    assert missing.missing == 1
    assert missing.affected == 0

    running = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert running.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running.id
    fallback = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(ok=False),
        log_dir=tmp_path,
        task_ids=[running.id],
        statuses=None,
        task_types=None,
    )
    assert fallback.affected == 1
    failed = await repo.get_task(running.id)
    assert failed is not None
    assert failed.status == TaskStatus.FAILED
    assert CANCEL_ERROR in (failed.error or "")

    a = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    b = await repo.create_task(task_type=TaskType.REFRESH, payload={})
    assert a.id is not None and b.id is not None
    by_type = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=None,
        task_types=[TaskType.SCRAPE],
    )
    assert by_type.affected == 1
    ra = await repo.get_task(a.id)
    rb = await repo.get_task(b.id)
    assert ra is not None and ra.status == TaskStatus.FAILED
    assert rb is not None and rb.status == TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_retry(repo: Repository, tmp_path: Path) -> None:
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "MIDV-123"})
    assert task.id is not None
    await repo.fail_task(task.id, error="test failure")
    body = await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[task.id],
        statuses=None,
        task_types=None,
    )
    assert body.affected == 1
    assert body.submitted == 1
    assert len(body.task_ids) == 1
    new_id = body.task_ids[0]
    assert new_id != task.id
    created = await repo.get_task(new_id)
    assert created is not None
    assert created.status == TaskStatus.QUEUED
    assert created.payload == {"number": "MIDV-123"}
    await repo.fail_task(task.id, error="drain")  # 已是 FAILED, 删掉以免后面 status=failed 再命中
    assert await repo.delete_tasks([task.id]) == 1

    queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert queued.id is not None
    skip = await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[queued.id],
        statuses=None,
        task_types=None,
    )
    assert skip.skipped == 1
    assert skip.affected == 0

    a = await repo.create_task(task_type=TaskType.SCRAPE, payload={"n": 1})
    b = await repo.create_task(task_type=TaskType.SCRAPE, payload={"n": 2})
    assert a.id is not None and b.id is not None
    await repo.fail_task(a.id, error="x")
    await finish_task(repo, b.id)
    filtered = await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.FAILED],
        task_types=None,
    )
    assert filtered.affected == 1
    assert filtered.submitted == 1


async def _done_parent_with_children(repo: Repository, n: int) -> tuple[int, list[int]]:
    parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == parent.id and parent.id is not None
    children = await repo.complete_task_with_followups(
        parent.id,
        result={},
        followups=[(f"scrape:{i}", TaskType.SCRAPE, {"number": f"N-{i}"}, 0) for i in range(n)],
    )
    return parent.id, [c.id for c in children if c.id is not None]


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_descendant_counts_queued_running_only(repo: Repository) -> None:
    parent, kids = await _done_parent_with_children(repo, 4)
    running = await repo.claim_next_task()
    assert running is not None and running.id in kids
    others = [k for k in kids if k != running.id]
    await finish_task(repo, others[0])
    await repo.fail_task(others[1], error="boom")
    # others[2] 仍排队, running 在跑: 共 2 个未完成
    assert await repo.descendant_counts([parent, others[2]]) == {parent: (2, 1)}
    assert await repo.descendant_counts([]) == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_descendant_counts_failed_only(repo: Repository) -> None:
    parent, kids = await _done_parent_with_children(repo, 2)
    await finish_task(repo, kids[0])
    await repo.fail_task(kids[1], error="boom")
    assert await repo.descendant_counts([parent]) == {parent: (0, 1)}


@pytest.mark.asyncio(loop_scope="function")
async def test_chain_counts_walks_the_chain_once_and_counts_shared_children_once(repo: Repository) -> None:
    """菱形多父只算一次; 被取消的不算失败; 后来又译成的影片不算翻译失败; 起点之间互为上下级时各算各的."""
    parent, kids = await _done_parent_with_children(repo, 6)
    failed, cancelled, untranslated, redone, middle, queued = kids
    async with repo._write_session() as session:
        for tid, values in {
            failed: {"status": TaskStatus.FAILED, "error": "boom"},
            cancelled: {"status": TaskStatus.FAILED, "error": CANCEL_ERROR},
            untranslated: {"status": TaskStatus.DONE, "result": {"metadata_id": 1, "translation_failed": ["title"]}},
            redone: {"status": TaskStatus.DONE, "result": {"metadata_id": 2, "translation_failed": ["title"]}},
            middle: {"status": TaskStatus.DONE, "result": {"metadata_id": 2}},
        }.items():
            await session.exec(update(Task).where(col(Task.id) == tid).values(**values))
        for shared in (failed, untranslated, queued):
            session.add(TaskLink(parent_task_id=middle, child_task_id=shared, key=f"again:{shared}"))
        grandchild = Task(type=TaskType.SCRAPE, payload={"number": "N-9"}, status=TaskStatus.FAILED, error="boom")
        session.add(grandchild)  # 只挂在 middle 下: 从 parent 数要走到第二层
        await session.flush()
        assert grandchild.id is not None
        session.add(TaskLink(parent_task_id=middle, child_task_id=grandchild.id, key="deep"))
        await session.commit()
    assert await repo.chain_counts([parent]) == {parent: (1, 2, 1)}
    assert await repo.chain_counts([parent, middle, queued]) == {parent: (1, 2, 1), middle: (1, 2, 1)}
    assert await repo.descendant_counts([parent, middle, queued]) == {parent: (1, 2), middle: (1, 2)}
    assert await repo.chain_counts([]) == {}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("retain_nothing")
async def test_batch_delete_reports_skip_reasons(repo: Repository, tmp_path: Path) -> None:
    parent, _ = await _done_parent_with_children(repo, 1)  # 子任务仍排队
    plain = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert plain.id is not None
    await finish_task(repo, plain.id)
    queued = await repo.create_task(task_type=TaskType.CLEANUP, payload={})
    assert queued.id is not None
    body = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[parent, plain.id, queued.id],
        statuses=None,
        task_types=None,
    )
    assert body.affected == 1
    assert body.skipped == 2
    assert body.skipped_status == 1
    assert body.skipped_pending_descendants == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_delete_splits_failed_descendant_skips(repo: Repository, tmp_path: Path) -> None:
    pending_parent, _ = await _done_parent_with_children(repo, 1)
    claimed = await repo.claim_next_task()  # 把上面的排队子任务占走, 免得下一棵树的父任务认领错对象
    assert claimed is not None
    failed_parent, kids = await _done_parent_with_children(repo, 1)
    assert pending_parent != failed_parent
    # 排队的是 failed_parent 的子任务 (claim 取走的是先入队的那个), 失败它
    await repo.fail_task(kids[0], error="boom")
    body = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[pending_parent, failed_parent],
        statuses=None,
        task_types=None,
    )
    assert body.affected == 0
    assert body.skipped == 2
    assert body.skipped_pending_descendants == 1
    assert body.skipped_failed_descendants == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_last_backfill_started_at_follows_done_backfill(repo: Repository) -> None:
    assert await repo.last_backfill_started_at() is None
    queued = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert queued.id is not None
    assert await repo.last_backfill_started_at() is None  # 只排队 / 没成功: 还没做过
    await repo.claim_next_task()
    await repo.fail_task(queued.id, error="boom")
    assert await repo.last_backfill_started_at() is None
    done = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert done.id is not None
    await finish_task(repo, done.id)
    assert await repo.last_backfill_started_at() is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_filter_delete_clears_scrape_and_backfill_once_backfill_done(
    repo: Repository, tmp_path: Path
) -> None:
    scrape = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert scrape.id is not None
    await finish_task(repo, scrape.id)
    backfill = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert backfill.id is not None
    first = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert first.affected == 0 and first.skipped_retained == 1
    await finish_task(repo, backfill.id)
    second = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert second.affected == 2 and second.skipped_retained == 0 and second.skipped_status == 0
    assert await repo.get_task(scrape.id) is None
    assert await repo.get_task(backfill.id) is None


async def _retry(repo: Repository, tmp_path: Path, ids: list[int]):
    return await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=ids,
        statuses=None,
        task_types=None,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_clones_into_original_group_and_marks_original(repo: Repository, tmp_path: Path) -> None:  # (fork)
    """克隆放回原任务所在的请求组; 原失败任务记下被谁重试, 不再计入组的失败数; 已重试过的不重复克隆."""
    group = await repo.create_task_group(TaskGroupKind.SUBMIT, "g")
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "MIDV-1"}, group_id=group.id)
    assert task.id is not None and task.group_id == group.id
    await repo.fail_task(task.id, error="boom", result={"outcomes": []})

    body = await _retry(repo, tmp_path, [task.id])
    assert body.submitted == 1
    clone = await repo.get_task(body.task_ids[0])
    assert clone is not None and clone.group_id == group.id
    assert clone.root_task_id is None  # 仍是无根裸任务, 不复用原链
    assert not (await repo.list_task_groups(kinds=[TaskGroupKind.RETRY]))[0]  # 没有另建 RETRY 组

    original = await repo.get_task(task.id)
    assert original is not None and original.status == TaskStatus.FAILED
    assert original.result == {"outcomes": [], RESULT_RETRIED_BY_KEY: clone.id}  # 既有结果保留

    stats = (await repo.task_group_stats([group.id]))[group.id]  # type: ignore[list-item]
    assert stats.total.failed == 0 and stats.total.retried == 1 and stats.total.queued == 1

    again = await _retry(repo, tmp_path, [task.id])  # 已重试过: 不再克隆, 按状态不适用计入 skipped
    assert again.submitted == 0 and again.skipped == 1 and again.skipped_status == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_without_group_creates_retry_group(repo: Repository, tmp_path: Path) -> None:  # (fork)
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "MIDV-2"})
    assert task.id is not None
    async with repo._write_session() as session:  # 模拟原任务没有请求组 (旧数据)
        row = await session.get(Task, task.id)
        assert row is not None
        row.group_id = None
        session.add(row)
        await session.commit()
    await repo.fail_task(task.id, error="boom")
    body = await _retry(repo, tmp_path, [task.id])
    clone = await repo.get_task(body.task_ids[0])
    assert clone is not None and clone.group_id is not None
    group = await repo.get_task_group(clone.group_id)
    assert group is not None and group.kind == TaskGroupKind.RETRY


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_skips_permanent_failures_by_error_kind(repo: Repository, tmp_path: Path) -> None:  # (fork)
    """对象已不存在的永久性失败按 error_kind 判断 (不看文案): 重试跳过并单独报数, 也不被标成已重试."""
    gone = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={"actor_id": 439})
    plain = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={"actor_id": 1})
    assert gone.id is not None and plain.id is not None
    # 两条的错误文案相同: 只有 error_kind 能区分.
    await repo.fail_task(gone.id, error="演员 439 不存在", result={RESULT_ERROR_KIND_KEY: "target_missing"})
    await repo.fail_task(plain.id, error="演员 439 不存在")

    body = await _retry(repo, tmp_path, [gone.id, plain.id])
    assert body.submitted == 1 and body.skipped_permanent == 1 and body.skipped == 1
    assert body.skipped_status == 0
    untouched = await repo.get_task(gone.id)
    assert untouched is not None and RESULT_RETRIED_BY_KEY not in (untouched.result or {})


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_done_scrape_with_translation_failure_retranslates(repo: Repository, tmp_path: Path) -> None:
    """(fork) 完成但翻译失败的刮削可点名重试: 克隆沿用原载荷、只复用缓存重译, 原任务记下重试编号; 普通完成任务仍跳过."""
    group = await repo.create_task_group(TaskGroupKind.SCAN, "lib", {})
    failed_tr = await repo.create_task(
        task_type=TaskType.SCRAPE,
        payload={"number": "ABC-001", "media_file_id": 7, "use_cache": [], "legacy_nfo": True},
        group_id=group.id,
    )
    plain = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": "ABC-002"}, group_id=group.id)
    assert failed_tr.id is not None and plain.id is not None
    await finish_task(repo, failed_tr.id, {"metadata_id": 1, "translation_failed": ["plot"]})
    await finish_task(repo, plain.id, {"metadata_id": 2})

    body = await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[failed_tr.id, plain.id],
        statuses=None,
        task_types=None,
    )
    assert body.affected == 1
    assert body.skipped == 1
    assert body.task_ids is not None and len(body.task_ids) == 1
    clone = await repo.get_task(body.task_ids[0])
    assert clone is not None
    assert clone.group_id == group.id
    assert clone.status == TaskStatus.QUEUED
    assert clone.payload["number"] == "ABC-001"
    assert clone.payload["media_file_id"] == 7
    assert clone.payload["legacy_nfo"] is True
    assert sorted(clone.payload["use_cache"]) == ["metadata", "trans"]
    assert clone.payload["no_organize"] is True
    original = await repo.get_task(failed_tr.id)
    assert original is not None and original.result is not None
    assert original.result[RESULT_RETRIED_BY_KEY] == clone.id

    again = await execute_task_batch(
        action=TaskBatchAction.RETRY,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[failed_tr.id],
        statuses=None,
        task_types=None,
    )
    assert again.affected == 0  # 已重试过的不再重复克隆


async def _set_status(repo: Repository, task_id: int, status: TaskStatus) -> None:  # (fork)
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == task_id).values(status=status))
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("statuses", "types", "affected", "left_in_group"),
    [
        # 整个请求: 排队与在跑的都取消, 已完成的不动
        (None, None, 4, {"done"}),
        # 只取消某一类: 别的类型照常
        (None, [TaskType.ACTOR_SCRAPE], 1, {"queued", "running", "done"}),
        # 只取消排队的: 在跑的继续
        ([TaskStatus.QUEUED], None, 3, {"running", "done"}),
        # 组里没有的类型: 什么也不动
        (None, [TaskType.ORGANIZE], 0, {"queued", "running", "done"}),
        # 只给不可取消的状态: 求交为空
        ([TaskStatus.DONE], None, 0, {"queued", "running", "done"}),
    ],
)
async def test_batch_cancel_scoped_to_group(  # (fork)
    repo: Repository,
    tmp_path: Path,
    statuses: list[TaskStatus] | None,
    types: list[TaskType] | None,
    affected: int,
    left_in_group: set[str],
) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "a")
    other = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "b")
    assert group.id is not None and other.id is not None
    ids = []
    for task_type in (TaskType.SCRAPE, TaskType.SCRAPE, TaskType.SCRAPE, TaskType.ACTOR_SCRAPE, TaskType.CLEANUP):
        task = await repo.create_task(task_type=task_type, payload={}, group_id=group.id)
        assert task.id is not None
        ids.append(task.id)
    await _set_status(repo, ids[2], TaskStatus.RUNNING)
    await finish_task(repo, ids[4])
    outside = await repo.create_task(task_type=TaskType.SCRAPE, payload={}, group_id=other.id)
    loose = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={})
    assert outside.id is not None and loose.id is not None

    body = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(ok=False),
        log_dir=tmp_path,
        task_ids=None,
        statuses=statuses,
        task_types=types,
        group_id=group.id,
    )
    assert body.affected == affected
    remaining = {t.status.value for t in await repo.find_tasks(task_ids=ids) if t.error != CANCEL_ERROR}
    assert remaining == left_in_group
    # 别的请求与零散任务一律不动
    for tid in (outside.id, loose.id):
        task = await repo.get_task(tid)
        assert task is not None and task.status == TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_group_cancel_sweeps_followups_spawned_while_cancelling(
    repo: Repository, tmp_path: Path
) -> None:  # (fork)
    """在跑的任务在两步之间刚好完成、往同组派生了排队后继: 也一并取消; 别的组的不碰."""
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "a")
    other = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "b")
    assert group.id is not None and other.id is not None
    running = await repo.create_task(task_type=TaskType.SCRAPE, payload={}, group_id=group.id)
    assert running.id is not None
    await _set_status(repo, running.id, TaskStatus.RUNNING)
    spawned: list[int] = []

    async def finish_then_spawn(task_id: int) -> bool:
        followups = await repo.complete_task_with_followups(
            task_id, result={}, followups=[("organize:1", TaskType.ORGANIZE, {}, 0)]
        )
        spawned.extend(t.id for t in followups if t.id is not None)
        elsewhere = await repo.create_task(task_type=TaskType.ORGANIZE, payload={}, group_id=other.id)
        assert elsewhere.id is not None
        spawned.append(elsewhere.id)
        return False

    body = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=finish_then_spawn,
        log_dir=tmp_path,
        task_ids=None,
        statuses=None,
        task_types=None,
        group_id=group.id,
    )
    assert body.affected == 1  # 跑完的不算取消, 只有它派生的后继
    followup, elsewhere = (await repo.get_task(spawned[0])), (await repo.get_task(spawned[1]))
    assert followup is not None and followup.group_id == group.id and followup.error == CANCEL_ERROR
    assert elsewhere is not None and elsewhere.status == TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_by_id_with_descendants(repo: Repository, tmp_path: Path) -> None:  # (fork)
    """按影片勾选取消: 点名的任务已完成时取消它还没做完的后续 (含多层); 已结束的后续不动; 不带开关时照旧只看点名的任务."""
    parent, kids = await _done_parent_with_children(repo, 3)
    first = await repo.claim_next_task()
    assert first is not None and first.id == kids[0]
    grand = await repo.complete_task_with_followups(
        kids[0], result={}, followups=[("organize:1", TaskType.ORGANIZE, {}, 0)]
    )
    assert len(grand) == 1 and grand[0].id is not None
    await finish_task(repo, kids[1])
    running = await repo.claim_next_task()
    assert running is not None and running.id == kids[2]
    assert await repo.pending_descendant_ids([parent]) == sorted([kids[2], grand[0].id])
    assert await repo.pending_descendant_ids([kids[1]]) == []
    assert await repo.pending_descendant_ids([]) == []

    plain = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=[parent],
        statuses=None,
        task_types=None,
    )
    assert (plain.affected, plain.skipped_status) == (0, 1)

    body = await execute_task_batch(
        action=TaskBatchAction.CANCEL,
        repo=repo,
        cancel_task=_cancel(ok=False),
        log_dir=tmp_path,
        task_ids=[parent, grand[0].id],  # 后裔本身也被点名时不重复计
        statuses=None,
        task_types=None,
        include_descendants=True,
    )
    assert (body.affected, body.skipped_status, body.missing) == (2, 1, 0)
    for tid in (kids[2], grand[0].id):
        task = await repo.get_task(tid)
        assert task is not None and task.status == TaskStatus.FAILED and task.error == CANCEL_ERROR
    for tid in (parent, kids[0], kids[1]):
        task = await repo.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE
