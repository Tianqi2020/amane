"""Q07: 刮削 / 重刮建整理后继时复用同一文件已排队的整理任务; 整理对「已按当前结果整理过」幂等跳过."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import MediaFileStatus, TaskGroupKind, TaskType
from amane.handlers import OrganizeHandler, OrganizePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")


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
        stale = await repo.create_task(
            TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7]), group_id=old_group.id
        )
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

    async def test_overlapping_scope_is_reused_and_scopes_merge(self, repo: Repository) -> None:
        stale = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[7, 8]))
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:7", TaskType.ORGANIZE, _organize([7]), -1)]
        )
        assert child.id == stale.id
        assert child.payload["media_file_ids"] == [7, 8]  # 不丢原先覆盖的文件

    async def test_other_files_get_a_new_task(self, repo: Repository) -> None:
        await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[1]))
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:2", TaskType.ORGANIZE, _organize([2]), -1)]
        )
        assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 2
        assert child.payload["media_file_ids"] == [2]

    async def test_running_organize_is_not_reused(self, repo: Repository) -> None:
        running = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[3]))
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id == running.id
        scrape_id = await _claimed_scrape(repo)
        [child] = await repo.complete_task_with_followups(
            scrape_id, None, [("organize:3", TaskType.ORGANIZE, _organize([3]), -1)]
        )
        assert child.id != running.id

    async def test_two_followups_never_take_the_same_queued_task(self, repo: Repository) -> None:
        stale = await repo.create_task(TaskType.ORGANIZE, OrganizePayload(library_id=1, media_file_ids=[4, 5]))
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
