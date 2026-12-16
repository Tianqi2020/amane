"""execute_task_batch / cleanup_task_artifacts: 不经 FastAPI lifespan."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.api.models.tasks import TaskBatchAction
from amane.api.support.task_batch import cleanup_task_artifacts, execute_task_batch
from amane.db.models import RESULT_ERROR_KIND_KEY, RESULT_RETRIED_BY_KEY, Task, TaskGroupKind, TaskStatus, TaskType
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
async def test_scrape_finished_after_the_backfill_is_still_retained(repo: Repository, tmp_path: Path) -> None:
    """保留按任务判断: 回填之前完成的刮削记录可清, 回填之后新产生的在下一次回填前照样保留."""
    before = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    actor_before = await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload={})
    assert before.id is not None and actor_before.id is not None
    await finish_task(repo, before.id)
    await finish_task(repo, actor_before.id)
    backfill = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload={})
    assert backfill.id is not None
    await finish_task(repo, backfill.id)
    after = await repo.create_task(task_type=TaskType.SCRAPE, payload={})
    assert after.id is not None
    await finish_task(repo, after.id)
    result = await execute_task_batch(
        action=TaskBatchAction.DELETE,
        repo=repo,
        cancel_task=_cancel(),
        log_dir=tmp_path,
        task_ids=None,
        statuses=[TaskStatus.DONE],
        task_types=None,
    )
    assert result.affected == 2 and result.skipped_retained == 1
    assert await repo.get_task(before.id) is None and await repo.get_task(actor_before.id) is None
    assert await repo.get_task(after.id) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_filter_delete_keeps_done_backfill_and_clears_scrape_once_done(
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
    assert second.affected == 1 and second.skipped_retained == 0 and second.skipped_status == 1
    assert await repo.get_task(scrape.id) is None
    assert await repo.get_task(backfill.id) is not None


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
