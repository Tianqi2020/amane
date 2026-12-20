"""请求分组: 入队归属、后继继承、共享演员任务、计数 / 阶段 / 预计剩余、按组清除."""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.db.models import (
    RESULT_RETRIED_BY_KEY,
    TASK_CANCEL_ERROR,
    Task,
    TaskGroupKind,
    TaskGroupStatus,
    TaskStatus,
    TaskType,
    is_cancel_error,
    system_cancel_error,
)
from amane.db.repo_types import _utcnow
from amane.db.repos.task_groups import ETA_STALE_SECONDS, TaskPhase
from amane.db.task_group_context import current_group_id
from amane.handlers import ScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _set(repo: Repository, task_id: int, **values: object) -> None:
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == task_id).values(**values))
        await session.commit()


async def _group_of(repo: Repository, task: Task) -> int | None:
    fresh = await repo.get_task(task.id or 0)
    assert fresh is not None
    return fresh.group_id


class TestAttribution:
    async def test_plain_task_goes_to_the_loose_group(self, repo: Repository) -> None:
        a = await repo.create_task(TaskType.CLEANUP, {})
        b = await repo.create_task(TaskType.CLEANUP, {})
        assert a.group_id is not None and a.group_id == b.group_id
        loose = await repo.get_task_group(a.group_id)
        assert loose is not None and loose.kind is TaskGroupKind.LOOSE

    async def test_explicit_group_wins(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN, "lib", {"library_id": 1})
        task = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group.id)
        assert task.group_id == group.id

    async def test_context_group_is_inherited_by_tasks_enqueued_inside(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        token = current_group_id.set(group.id)
        try:
            inherited = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1})
            scrapes = await repo.submit_scrape_tasks([_scrape("INH-1", 1)])
        finally:
            current_group_id.reset(token)
        assert inherited.group_id == group.id
        assert scrapes[0][0].group_id == group.id

    async def test_followups_inherit_the_parent_group_not_the_context(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN, "lib")
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group.id)
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == parent.id
        children = await repo.complete_task_with_followups(
            parent.id or 0,
            {"ok": True},
            [("scrape:1", TaskType.SCRAPE, {"number": "F-1"}, 0), ("organize", TaskType.ORGANIZE, {}, 0)],
        )
        assert [c.group_id for c in children] == [group.id, group.id]

    async def test_followups_of_a_legacy_parent_fall_back_to_loose(self, repo: Repository) -> None:
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
        await _set(repo, parent.id or 0, group_id=None)
        await repo.claim_next_task()
        [child] = await repo.complete_task_with_followups(
            parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "L-1"}, 0)]
        )
        loose = await repo.get_task_group(child.group_id or 0)
        assert loose is not None and loose.kind is TaskGroupKind.LOOSE

    async def test_shared_actor_task_keeps_the_first_group(self, repo: Repository) -> None:
        """演员刮削按 actor_id 去重合并: 后来的请求复用既有任务, 归属与计数都留在首个组."""
        first = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "a")
        second = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "b")
        t1 = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7}, group_id=first.id)
        t2 = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7}, group_id=second.id)
        assert t1.id == t2.id
        assert t2.group_id == first.id
        stats = await repo.task_group_stats([first.id or 0, second.id or 0])
        assert stats[first.id or 0].total.total == 1
        assert stats[second.id or 0].total.total == 0

    async def test_scrape_overwrite_moves_to_the_explicit_group_only(self, repo: Repository) -> None:
        old = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "old")
        new = await repo.create_task_group(TaskGroupKind.RETRANSLATE, "new")
        [(task, _)] = await repo.submit_scrape_tasks([_scrape("OVR-1", 5)], group_id=old.id)
        # 未显式指定组的覆盖不动归属 (落到零散组的单部手动提交).
        [(again, overwritten)] = await repo.submit_scrape_tasks([_scrape("OVR-1", 5)])
        assert overwritten and again.id == task.id and await _group_of(repo, again) == old.id
        [(moved, overwritten)] = await repo.submit_scrape_tasks([_scrape("OVR-1", 5)], group_id=new.id)
        assert overwritten and await _group_of(repo, moved) == new.id

    async def test_retry_clones_go_to_the_given_group(self, repo: Repository) -> None:
        failed = await repo.create_task(TaskType.CLEANUP, {})
        group = await repo.create_task_group(TaskGroupKind.RETRY)
        [clone] = await repo.retry_tasks([failed], group_id=group.id)
        assert clone.group_id == group.id

    async def test_enqueue_reactivates_a_finished_group(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN)
        await repo.refresh_task_group_status([group.id or 0])
        task = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group.id)
        assert (await repo.get_task_group(group.id or 0)).status is TaskGroupStatus.ACTIVE  # type: ignore[union-attr]
        await _set(repo, task.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        await repo.refresh_task_group_status([group.id or 0])
        assert (await repo.get_task_group(group.id or 0)).status is TaskGroupStatus.FINISHED  # type: ignore[union-attr]


def _scrape(number: str, media_file_id: int) -> ScrapePayload:
    return ScrapePayload(number=number, media_file_id=media_file_id)


class TestStats:
    async def test_counts_percent_and_phases(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        gid = group.id or 0
        scrapes = await repo.create_tasks(TaskType.SCRAPE, [{"number": f"S-{i}"} for i in range(4)], group_id=gid)
        organize = await repo.create_task(TaskType.ORGANIZE, {}, group_id=gid)
        actor = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1}, group_id=gid)
        await _set(repo, scrapes[0].id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        await _set(repo, scrapes[1].id or 0, status=TaskStatus.FAILED, finished_at=_utcnow())
        await _set(repo, scrapes[2].id or 0, status=TaskStatus.RUNNING)
        await _set(repo, actor.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())

        stats = (await repo.task_group_stats([gid]))[gid]
        assert (stats.total.queued, stats.total.running, stats.total.done, stats.total.failed) == (2, 1, 2, 1)
        assert stats.total.total == 6
        assert stats.percent == 50
        scrape = stats.phases[TaskPhase.SCRAPE]
        assert (scrape.queued, scrape.running, scrape.done, scrape.failed) == (1, 1, 1, 1)
        assert stats.phases[TaskPhase.ORGANIZE].queued == 1
        assert stats.phases[TaskPhase.ACTOR].done == 1
        assert stats.phases[TaskPhase.OTHER].total == 0
        assert organize.id is not None

    async def test_percent_is_floored_and_hits_100_only_when_done(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        gid = group.id or 0
        tasks = await repo.create_tasks(TaskType.CLEANUP, [{}, {}, {}], group_id=gid)
        await _set(repo, tasks[0].id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        await _set(repo, tasks[1].id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        assert (await repo.task_group_stats([gid]))[gid].percent == 66
        await _set(repo, tasks[2].id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        assert (await repo.task_group_stats([gid]))[gid].percent == 100

    async def test_eta_from_recent_completion_rate(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        gid = group.id or 0
        tasks = await repo.create_tasks(TaskType.CLEANUP, [{} for _ in range(8)], group_id=gid)
        now = _utcnow()
        # 5 条完成, 每 10 秒一条, 最近一条在 5 秒前; 还剩 3 条 -> 约 30 秒.
        for i, task in enumerate(tasks[:5]):
            await _set(
                repo, task.id or 0, status=TaskStatus.DONE, finished_at=now - timedelta(seconds=5 + 10 * (4 - i))
            )
        eta = (await repo.task_group_stats([gid]))[gid].eta_seconds
        assert eta == 30

    async def test_eta_is_withheld_without_enough_or_fresh_samples(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        gid = group.id or 0
        tasks = await repo.create_tasks(TaskType.CLEANUP, [{} for _ in range(6)], group_id=gid)
        now = _utcnow()
        for i, task in enumerate(tasks[:2]):
            await _set(repo, task.id or 0, status=TaskStatus.DONE, finished_at=now - timedelta(seconds=i + 1))
        assert (await repo.task_group_stats([gid]))[gid].eta_seconds is None  # 样本不足
        for i, task in enumerate(tasks[2:4]):
            stale = now - timedelta(seconds=ETA_STALE_SECONDS + 100 + i)
            await _set(repo, task.id or 0, status=TaskStatus.DONE, finished_at=stale)
        # 现有 4 个样本, 但最近一条也已完成 2 秒前 -> 有估算; 把前两条改旧后只剩旧样本.
        for task in tasks[:2]:
            await _set(repo, task.id or 0, finished_at=now - timedelta(seconds=ETA_STALE_SECONDS + 300))
        assert (await repo.task_group_stats([gid]))[gid].eta_seconds is None  # 最近一条完成太久远

    async def test_status_cache_is_healed_when_read(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN)
        task = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=group.id)
        await _set(repo, task.id or 0, status=TaskStatus.FAILED, finished_at=_utcnow())
        await repo.task_group_stats([group.id or 0])
        healed = await repo.get_task_group(group.id or 0)
        assert healed is not None and healed.status is TaskGroupStatus.FINISHED

    async def test_overview_counts_remaining_by_phase(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        await repo.create_tasks(TaskType.SCRAPE, [{"number": "O-1"}, {"number": "O-2"}], group_id=group.id)
        await repo.create_task(TaskType.ORGANIZE, {}, group_id=group.id)
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 3}, group_id=group.id)
        await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
        overview = await repo.task_overview()
        assert (overview.scrape, overview.organize, overview.actor, overview.active_groups) == (2, 1, 1, 1)


class TestListing:
    async def test_groups_without_tasks_are_hidden_and_active_come_first(self, repo: Repository) -> None:
        empty = await repo.create_task_group(TaskGroupKind.SCAN, "empty")
        done = await repo.create_task_group(TaskGroupKind.SCAN, "done")
        busy = await repo.create_task_group(TaskGroupKind.SCAN, "busy")
        finished_task = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=done.id)
        await repo.create_task(TaskType.REFRESH, {"library_id": 2}, group_id=busy.id)
        await _set(repo, finished_task.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())

        groups, total = await repo.list_task_groups()
        assert [g.title for g in groups] == ["busy", "done"] and total == 2
        assert empty.id not in {g.id for g in groups}
        only_finished, _ = await repo.list_task_groups(statuses=[TaskGroupStatus.FINISHED])
        assert [g.title for g in only_finished] == ["done"]

    async def test_group_tasks_one_row_per_film(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN)
        gid = group.id or 0
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=gid)
        await repo.claim_next_task()
        children = await repo.complete_task_with_followups(
            parent.id or 0, None, [("scrape:a", TaskType.SCRAPE, {"number": "A-1"}, 0)]
        )
        scrape = children[0]
        await repo.claim_next_task()
        organize = await repo.complete_task_with_followups(
            scrape.id or 0, None, [("organize", TaskType.ORGANIZE, {"library_id": 1}, 0)]
        )

        films, films_total = await repo.list_group_tasks(gid, films_only=True)
        # 刮削派生的整理折进刮削行; 扫描根任务与刮削各自一行.
        assert {t.id for t in films} == {parent.id, scrape.id} and films_total == 2
        everything, all_total = await repo.list_group_tasks(gid, films_only=False)
        assert {t.id for t in everything} == {parent.id, scrape.id, organize[0].id} and all_total == 3
        organize_only, _ = await repo.list_group_tasks(gid, films_only=False, phase=TaskPhase.ORGANIZE)
        assert [t.id for t in organize_only] == [organize[0].id]

    async def test_group_tasks_are_paged_and_unfinished_first(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT)
        gid = group.id or 0
        tasks = await repo.create_tasks(TaskType.CLEANUP, [{} for _ in range(5)], group_id=gid)
        await _set(repo, tasks[0].id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        await _set(repo, tasks[1].id or 0, status=TaskStatus.RUNNING)
        page1, total = await repo.list_group_tasks(gid, limit=2)
        page2, _ = await repo.list_group_tasks(gid, limit=2, offset=2)
        assert total == 5
        assert page1[0].id == tasks[1].id  # 运行中的在最前
        assert tasks[0].id not in {t.id for t in page1 + page2}  # 完成的排在最后一页


class TestClearing:
    async def _group(self, repo: Repository, *statuses: TaskStatus | tuple[TaskStatus, str]) -> int:
        group = await repo.create_task_group(TaskGroupKind.SCAN, "g")
        for item in statuses:
            status, error = item if isinstance(item, tuple) else (item, None)
            task = await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
            await _set(repo, task.id or 0, status=status, error=error, finished_at=_utcnow())
        return group.id or 0

    async def test_clears_done_and_cancelled_and_keeps_failed_and_active(self, repo: Repository) -> None:
        gid = await self._group(
            repo,
            TaskStatus.DONE,
            (TaskStatus.FAILED, TASK_CANCEL_ERROR),
            (TaskStatus.FAILED, "boom"),
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
        )
        outcome = await repo.clear_group_tasks(gid)
        assert outcome.deleted == 2 and outcome.kept_status == 3 and outcome.remaining == 3
        left = {t.status for t in (await repo.list_group_tasks(gid, films_only=False))[0]}
        assert left == {TaskStatus.FAILED, TaskStatus.QUEUED, TaskStatus.RUNNING}

    async def test_clears_failed_originals_whose_retry_clone_is_done(self, repo: Repository) -> None:
        """(fork) 失败但已被重试、克隆任务已 DONE 的行默认可清; 克隆还没做完 / 失败的原行保留."""
        gid = await self._group(
            repo, (TaskStatus.FAILED, "boom"), (TaskStatus.FAILED, "boom"), (TaskStatus.FAILED, "boom"), TaskStatus.DONE
        )
        tasks = (await repo.list_group_tasks(gid, films_only=False))[0]
        failed = sorted((t for t in tasks if t.status is TaskStatus.FAILED), key=lambda t: t.id or 0)
        done_clone = next(t for t in tasks if t.status is TaskStatus.DONE)
        queued_clone = await repo.create_task(TaskType.CLEANUP, {}, group_id=gid)
        await _set(repo, failed[0].id or 0, result={RESULT_RETRIED_BY_KEY: done_clone.id})
        await _set(repo, failed[1].id or 0, result={RESULT_RETRIED_BY_KEY: queued_clone.id})
        # failed[2] 没被重试过.
        outcome = await repo.clear_group_tasks(gid)
        assert set(outcome.deleted_ids) == {failed[0].id, done_clone.id}
        left = {t.id for t in (await repo.list_group_tasks(gid, films_only=False))[0]}
        assert left == {failed[1].id, failed[2].id, queued_clone.id}

    async def test_include_failed_still_never_touches_queued_or_running(self, repo: Repository) -> None:
        gid = await self._group(
            repo, TaskStatus.DONE, (TaskStatus.FAILED, "boom"), TaskStatus.QUEUED, TaskStatus.RUNNING
        )
        outcome = await repo.clear_group_tasks(gid, include_failed=True)
        assert outcome.deleted == 2 and outcome.remaining == 2
        left = {t.status for t in (await repo.list_group_tasks(gid, films_only=False))[0]}
        assert left == {TaskStatus.QUEUED, TaskStatus.RUNNING}

    async def test_large_groups_are_deleted_in_batches(self, repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
        from amane.db.repos import task_groups as module

        monkeypatch.setattr(module, "CLEAR_BATCH", 2)
        gid = await self._group(repo, *([TaskStatus.DONE] * 5), TaskStatus.QUEUED)
        outcome = await repo.clear_group_tasks(gid)
        assert outcome.deleted == 5 and len(outcome.deleted_ids) == 5 and outcome.remaining == 1

    async def test_status_is_rechecked_in_the_delete_statement(self, repo: Repository) -> None:
        """候选取出后到删除之间任务被重新排队 (如重试) 也不会被删: 删除语句自带状态条件."""
        gid = await self._group(repo, TaskStatus.DONE)
        [task] = (await repo.list_group_tasks(gid, films_only=False))[0]
        await _set(repo, task.id or 0, status=TaskStatus.QUEUED)
        outcome = await repo.clear_group_tasks(gid)
        assert outcome.deleted == 0 and await repo.get_task(task.id or 0) is not None

    @pytest.mark.usefixtures("retain_nothing")
    async def test_descendant_protection_keeps_the_parent(self, repo: Repository) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
        gid = group.id or 0
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=gid)
        await repo.claim_next_task()
        [child] = await repo.complete_task_with_followups(
            parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "C-1"}, 0)]
        )
        await _set(repo, child.id or 0, status=TaskStatus.FAILED, error="boom", finished_at=_utcnow())
        outcome = await repo.clear_group_tasks(gid)
        assert outcome.deleted == 0 and outcome.protected_ids == [parent.id]
        assert await repo.get_task(parent.id or 0) is not None
        # 一并清失败的后, 父子都能删.
        outcome = await repo.clear_group_tasks(gid, include_failed=True)
        assert outcome.deleted == 2 and outcome.remaining == 0

    async def test_loose_and_history_groups_are_cleared_by_task(self, repo: Repository) -> None:
        loose = await repo.create_task(TaskType.CLEANUP, {})
        await _set(repo, loose.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        outcome = await repo.clear_group_tasks(loose.group_id or 0)
        assert outcome.deleted == 1
        await repo.prune_empty_task_groups([loose.group_id or 0])
        assert (
            await repo.get_task_group(loose.group_id or 0) is None
        )  # 零散任务组按天分组, 空了同样删, 当天再有任务时重建

    async def test_cancelled_is_counted_apart_from_failed(self, repo: Repository) -> None:
        gid = await self._group(repo, TaskStatus.DONE, (TaskStatus.FAILED, TASK_CANCEL_ERROR), (TaskStatus.FAILED, "x"))
        stats = (await repo.task_group_stats([gid]))[gid]
        assert (stats.total.done, stats.total.failed, stats.total.cancelled) == (1, 1, 1)
        assert stats.percent == 100

    async def test_system_cancelled_is_counted_as_cancelled_not_failed(self, repo: Repository) -> None:
        """(fork) 「已由系统取消」(带或不带原因) 与用户取消一样单独计, 不算失败, 清除时也一并清掉."""
        gid = await self._group(
            repo,
            TaskStatus.DONE,
            (TaskStatus.FAILED, TASK_CANCEL_ERROR),
            (TaskStatus.FAILED, system_cancel_error()),
            (TaskStatus.FAILED, system_cancel_error("改为逐个提交")),
            (TaskStatus.FAILED, "x"),
        )
        stats = (await repo.task_group_stats([gid]))[gid]
        assert (stats.total.done, stats.total.failed, stats.total.cancelled) == (1, 1, 3)
        outcome = await repo.clear_group_tasks(gid)
        assert outcome.deleted == 4 and outcome.kept_status == 1

    async def test_is_cancel_error(self) -> None:
        assert is_cancel_error(TASK_CANCEL_ERROR)
        assert is_cancel_error(system_cancel_error()) and is_cancel_error(system_cancel_error("a b"))
        assert system_cancel_error("  ") == "已由系统取消" and system_cancel_error("x") == "已由系统取消（x）"
        assert not is_cancel_error(None) and not is_cancel_error("boom") and not is_cancel_error("")

    async def test_groups_with_tasks_skips_empty_groups(self, repo: Repository) -> None:
        empty = await repo.create_task_group(TaskGroupKind.SCAN)
        full = await self._group(repo, TaskStatus.DONE)
        assert await repo.groups_with_tasks() == [full]
        assert await repo.groups_with_tasks([empty.id or 0]) == []

    async def test_prune_all_removes_only_empty_non_loose_groups(self, repo: Repository) -> None:
        empty = await repo.create_task_group(TaskGroupKind.SCAN)
        full = await self._group(repo, TaskStatus.DONE)
        assert await repo.prune_empty_task_groups() == 1
        assert await repo.get_task_group(empty.id or 0) is None and await repo.get_task_group(full) is not None

    async def test_group_ids_are_never_reused(self, repo: Repository) -> None:
        first = await repo.create_task_group(TaskGroupKind.SCAN)
        await repo.prune_empty_task_groups([first.id or 0])
        second = await repo.create_task_group(TaskGroupKind.SCAN)
        assert (second.id or 0) > (first.id or 0)

    async def test_prune_removes_empty_loose_day_groups(self, repo: Repository) -> None:
        loose_task = await repo.create_task(TaskType.CLEANUP, {})
        loose_id = loose_task.group_id or 0
        scan = await repo.create_task_group(TaskGroupKind.SCAN)
        removed = await repo.prune_empty_task_groups([scan.id or 0])
        assert removed == 1 and await repo.get_task_group(scan.id or 0) is None
        await repo.delete_tasks([loose_task.id])
        assert await repo.prune_empty_task_groups([loose_id]) == 1
        assert await repo.get_task_group(loose_id) is None


@pytest.mark.parametrize("kind", list(TaskGroupKind))
async def test_every_group_kind_round_trips(repo: Repository, kind: TaskGroupKind) -> None:
    group = await repo.create_task_group(kind, "t", {"k": 1})
    loaded = await repo.get_task_group(group.id or 0)
    assert loaded is not None and (loaded.kind, loaded.title, loaded.params) == (kind, "t", {"k": 1})
