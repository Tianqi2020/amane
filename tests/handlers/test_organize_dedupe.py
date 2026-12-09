"""Q07: 刮削 / 重刮建整理后继时复用同一文件已排队的整理任务; 整理对「已按当前结果整理过」幂等跳过."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.config import HotSettings
from amane.db.models import MediaFileStatus, Task, TaskGroupKind, TaskStatus, TaskType
from amane.db.repo_types import _utcnow
from amane.handlers import OrganizeHandler, OrganizePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _auto(file_ids: list[int], *, library_id: int = 1) -> OrganizePayload:
    """刮削派生的自动整理 (带 skip_organized)."""
    return OrganizePayload(library_id=library_id, media_file_ids=file_ids, skip_organized=True)


def _organize(file_ids: list[int], *, library_id: int = 1) -> dict[str, object]:
    return OrganizePayload(library_id=library_id, media_file_ids=file_ids, skip_organized=True).model_dump(mode="json")


async def _claimed_scrape(repo: Repository, group_id: int | None = None) -> int:
    scrape = await repo.create_task(TaskType.SCRAPE, {"number": "Q07-1"}, priority=10, group_id=group_id)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == scrape.id
    return scrape.id or 0


class TestFollowupReuse:
    async def test_reuses_the_queued_organize_of_the_same_file(self, repo: Repository) -> None:
        old_group = await repo.create_task_group(TaskGroupKind.SCAN, "old")
        stale = await repo.create_task(TaskType.ORGANIZE, _auto([7]), group_id=old_group.id)
        new_group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "new")
        scrape_id = await _claimed_scrape(repo, new_group.id)

        [child] = await repo.complete_task_with_followups(
            scrape_id, {"ok": True}, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )

        assert child.id == stale.id
        organizes = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
        assert [t.id for t in organizes] == [stale.id]
        reused = organizes[0]
        assert reused.group_id == new_group.id  # 移到新组
        assert reused.root_task_id == scrape_id
        assert reused.payload["skip_organized"] is True  # 载荷以新的为准
        links = await repo.list_children(scrape_id)
        assert [task.id for task, _ in links] == [stale.id]

    async def test_manual_organize_is_never_taken_over(self, repo: Repository) -> None:
        """手动 / 批量提交的整理 (不带 skip_organized) 保持原样: 不被复用, 选项与标志不变."""
        manual = await repo.create_task(
            TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7], write_nfo=False)
        )
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id != manual.id
        kept = await repo.get_task(manual.id or 0)
        assert kept is not None and kept.root_task_id is None
        assert kept.payload["skip_organized"] is False and kept.payload["write_nfo"] is False
        assert kept.payload["media_file_ids"] == [7]

    async def test_facet_sync_organize_is_never_taken_over(self, repo: Repository) -> None:
        """分类改名同步 (handlers/nfo_field_sync.py) 建的整理同样不被接管."""
        sync = await repo.create_task(
            TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[9], write_nfo=True)
        )
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:9", TaskType.ORGANIZE, _organize([9]), -1)]
        )
        assert child.id != sync.id
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 2

    async def test_auto_organize_with_different_options_is_not_reused(self, repo: Repository) -> None:
        other = OrganizePayload(library_id=1, media_file_ids=[6], skip_organized=True, prune_empty_dirs=False)
        queued = await repo.create_task(TaskType.ORGANIZE, other)
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:6", TaskType.ORGANIZE, _organize([6]), -1)]
        )
        assert child.id != queued.id

    async def _legacy(self, repo: Repository, ids: list[int], *, with_parent: bool, **opts: object) -> Task:
        """PR 62 之前的整理载荷: 没有 skip_organized 键."""
        payload = OrganizePayload(library_id=1, media_file_ids=ids).model_dump(mode="json")
        del payload["skip_organized"]
        payload.update(opts)
        parent_id = await _claimed_scrape(repo) if with_parent else None
        if parent_id is None:
            return await repo.create_task(TaskType.ORGANIZE, payload)
        [child] = await repo.complete_task_with_followups(
            parent_id, None, [("organize:x", TaskType.ORGANIZE, payload, -1)]
        )
        return child

    async def test_legacy_auto_organize_with_scrape_parent_is_reused(self, repo: Repository) -> None:
        legacy = await self._legacy(repo, [7], with_parent=True)
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id == legacy.id
        assert child.payload["skip_organized"] is True
        assert child.root_task_id == scrape_id

    async def test_legacy_without_parent_is_not_reused(self, repo: Repository) -> None:
        legacy = await self._legacy(repo, [7], with_parent=False)
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id != legacy.id

    async def test_legacy_with_different_options_is_not_reused(self, repo: Repository) -> None:
        legacy = await self._legacy(repo, [7], with_parent=True, prune_empty_dirs=False)
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id != legacy.id

    async def test_explicit_false_with_scrape_parent_is_not_reused(self, repo: Repository) -> None:
        parent_id = await _claimed_scrape(repo)
        payload = OrganizePayload(library_id=1, media_file_ids=[7], skip_organized=False).model_dump(mode="json")
        [manual] = await repo.complete_task_with_followups(
            parent_id, None, [("organize:x", TaskType.ORGANIZE, payload, -1)]
        )
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id != manual.id

    async def test_overlapping_scope_is_reused_and_scopes_merge(self, repo: Repository) -> None:
        stale = await repo.create_task(TaskType.ORGANIZE, _auto([7, 8]))
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id == stale.id
        assert child.payload["media_file_ids"] == [7, 8]  # 不丢原先覆盖的文件

    async def test_other_files_get_a_new_task(self, repo: Repository) -> None:
        await repo.create_task(TaskType.ORGANIZE, _auto([1]))
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:2", TaskType.ORGANIZE, _organize([2]), -1)]
        )
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 2
        assert child.payload["media_file_ids"] == [2]

    async def test_running_organize_is_not_reused(self, repo: Repository) -> None:
        running = await repo.create_task(TaskType.ORGANIZE, _auto([3]))
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == running.id
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:3", TaskType.ORGANIZE, _organize([3]), -1)]
        )
        assert child.id != running.id

    async def test_two_followups_never_take_the_same_queued_task(self, repo: Repository) -> None:
        stale = await repo.create_task(TaskType.ORGANIZE, _auto([4, 5]))
        scrape_id = await _claimed_scrape(repo)
        children = await repo.complete_task_with_followups(
            scrape_id,
            None,
            [
                ("organize:4", TaskType.ORGANIZE, _organize([4]), -1),
                ("organize:5", TaskType.ORGANIZE, _organize([5]), -1),
            ],
        )
        assert len({c.id for c in children}) == 2 and stale.id in {c.id for c in children}


async def _organized_file(repo: Repository, tmp_path: Path) -> tuple[int, int]:
    lib_root = tmp_path / "lib"
    incoming = lib_root / "incoming"
    incoming.mkdir(parents=True)
    src = incoming / "MIDV-123.mp4"
    src.write_bytes(b"video")
    lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=False, auto_organize=True)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="MIDV-123", studio="Studio")
    assert meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(src), number="MIDV-123", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    return lib.id, media.id


class TestIdempotentExecution:
    async def test_second_auto_organize_skips_what_is_already_organized(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        lib_id, media_id = await _organized_file(repo, tmp_path)
        handler = OrganizeHandler(repo, HotSettings(), resource_store)
        first = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id], skip_organized=True))
        assert first.result is not None and first.result.organized == 1 and first.result.already_organized == 0
        # 整理的完成记录: 与 worker 一致, 由 DONE 的 ORGANIZE 任务结果体现.
        task = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
        await repo.claim_next_task()
        await repo.complete_task(task.id or 0, first.result.model_dump(mode="json"))

        second = await handler.handle(
            OrganizePayload(library_id=lib_id, media_file_ids=[media_id], skip_organized=True)
        )
        assert second.success is True and second.result is not None
        assert (second.result.organized, second.result.already_organized, second.result.failed) == (0, 1, 0)

        # 手动提交 (不带 skip_organized) 仍照常整理, 不被记录挡住.
        manual = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=[media_id]))
        assert manual.result is not None and manual.result.already_organized == 0

    async def test_missing_source_is_skipped_and_counted(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        lib_id, media_id = await _organized_file(repo, tmp_path)
        media = await repo.get_media_file(media_id)
        assert media is not None
        Path(media.path).unlink()
        result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
            OrganizePayload(library_id=lib_id, media_file_ids=[media_id], skip_organized=True)
        )
        assert result.success is True and result.result is not None
        assert result.result.organized == 0 and result.result.failed == 0


class TestOrganizedJudgement:
    """H2: 按整理的「开始」时间对比刮削完成时间, 整理在刮削运行中开始的不算按当前结果整理过."""

    async def _task(self, repo: Repository, task_type: TaskType, payload: dict, **values: object) -> int:
        task = await repo.create_task(task_type, payload)
        async with repo._write_session() as session:
            await session.exec(update(Task).where(col(Task.id) == task.id).values(**values))
            await session.commit()
        return task.id or 0

    async def test_organize_started_during_a_running_scrape_does_not_count(
        self, repo: Repository, tmp_path: Path
    ) -> None:
        lib_id, media_id = await _organized_file(repo, tmp_path)
        media = await repo.get_media_file(media_id)
        assert media is not None
        base = _utcnow() + timedelta(seconds=10)

        def at(n: int) -> datetime:
            return base + timedelta(seconds=n)

        scrape_payload = {"number": "MIDV-123", "media_file_id": media_id}
        organize_payload = {"library_id": lib_id, "media_file_ids": [media_id]}
        done = {"organized": 1, "misfit": 0}
        # S2 (t0 开始, t2 完成) 运行期间 O1 (t1 开始) 用的是旧元数据, 它在 S2 完成后 (t3) 才结束.
        await self._task(
            repo, TaskType.SCRAPE, scrape_payload, status=TaskStatus.DONE, started_at=at(0), finished_at=at(2)
        )
        await self._task(
            repo,
            TaskType.ORGANIZE,
            organize_payload,
            status=TaskStatus.DONE,
            result=done,
            started_at=at(1),
            finished_at=at(3),
        )
        # S2 完成后建的 O2: O1 不算按当前结果整理过, O2 不得跳过.
        assert await repo.organized_media_file_ids([media]) == set()
        # 在 S2 完成之后才开始的整理 (t4) 才算.
        await self._task(
            repo,
            TaskType.ORGANIZE,
            organize_payload,
            status=TaskStatus.DONE,
            result=done,
            started_at=at(4),
            finished_at=at(5),
        )
        assert await repo.organized_media_file_ids([media]) == {media_id}

    async def test_o2_after_a_racing_o1_is_not_skipped_by_the_handler(
        self, repo: Repository, resource_store: ResourceStore, tmp_path: Path
    ) -> None:
        lib_id, media_id = await _organized_file(repo, tmp_path)
        base = _utcnow() + timedelta(seconds=10)
        await self._task(
            repo,
            TaskType.SCRAPE,
            {"number": "MIDV-123", "media_file_id": media_id},
            status=TaskStatus.DONE,
            started_at=base,
            finished_at=base + timedelta(seconds=2),
        )
        await self._task(
            repo,
            TaskType.ORGANIZE,
            {"library_id": lib_id, "media_file_ids": [media_id]},
            status=TaskStatus.DONE,
            result={"organized": 1, "misfit": 0},
            started_at=base + timedelta(seconds=1),
            finished_at=base + timedelta(seconds=3),
        )
        result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
            _auto([media_id]).model_copy(update={"library_id": lib_id})
        )
        assert result.result is not None
        assert (result.result.already_organized, result.result.organized) == (0, 1)


class TestSingleEntry:
    """所有提交整理的入口 (repo.enqueue_organize) 不给同一文件重复排队."""

    async def test_covered_file_is_not_queued_again(self, repo: Repository) -> None:
        old = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7, 8]))
        group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "g")
        got = await repo.enqueue_organize(OrganizePayload(library_id=1, media_file_ids=[7]), group_id=group.id)
        assert [(t.id, reused) for t, reused in got] == [(old.id, True)]
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1
        reloaded = await repo.get_task(old.id or 0)
        assert reloaded is not None and reloaded.group_id != group.id  # 复用不改原组

    async def test_different_options_create_new(self, repo: Repository) -> None:
        await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7]))
        for other in (
            OrganizePayload(library_id=1, media_file_ids=[7], write_nfo=False),
            OrganizePayload(library_id=1, media_file_ids=[7], prune_empty_dirs=False),
            OrganizePayload(library_id=2, media_file_ids=[7]),
        ):
            [(task, reused)] = await repo.enqueue_organize(other)
            assert reused is False and task.payload["media_file_ids"] == [7]
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 5

    async def test_partial_cover_creates_only_the_rest(self, repo: Repository) -> None:
        old = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7]))
        got = await repo.enqueue_organize(OrganizePayload(library_id=1, media_file_ids=[7, 8, 9]))
        assert [reused for _, reused in got] == [True, False]
        assert got[0][0].id == old.id
        assert got[1][0].payload["media_file_ids"] == [8, 9]

    async def test_running_does_not_cover(self, repo: Repository) -> None:
        old = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7]))
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == old.id
        [(task, reused)] = await repo.enqueue_organize(OrganizePayload(library_id=1, media_file_ids=[7]))
        assert reused is False and task.id != old.id

    async def test_concurrent_calls_create_one(self, repo: Repository) -> None:
        import asyncio

        payload = OrganizePayload(library_id=1, media_file_ids=[7])
        results = await asyncio.gather(*(repo.enqueue_organize(payload) for _ in range(4)))
        assert len({t.id for got in results for t, _ in got}) == 1
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1
        assert sorted(reused for got in results for _, reused in got) == [False, True, True, True]

    async def test_skip_organized_flag_does_not_matter(self, repo: Repository) -> None:
        auto = await repo.create_task(TaskType.ORGANIZE, _auto([7]))
        [(task, reused)] = await repo.enqueue_organize(OrganizePayload(library_id=1, media_file_ids=[7]))
        assert reused is True and task.id == auto.id
        plain = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[8]))
        [(task, reused)] = await repo.enqueue_organize(_auto([8]))
        assert reused is True and task.id == plain.id
