"""(fork) 删文件记录与任务记录: 记进修改记录, 能放回; 放回的任务不自己跑."""

import pytest
from sqlmodel import SQLModel, select

from amane.db.models import MediaFile, Task, TaskGroup, TaskStatus
from amane.db.repository import Repository
from amane.enums import TaskType
from amane.parsing import StereoFormat

pytestmark = pytest.mark.asyncio


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _restore_all(repo: Repository, kind: str) -> list:
    records, _ = await repo.list_undo_records(kind=kind)
    results = [await repo.restore_undo(r.id or 0) for r in records]
    assert all(r is not None and not r.missing for r in results)
    return results


async def test_deleted_file_records_come_back(repo: Repository) -> None:
    library = await repo.create_library(name="库", path="/lib")
    meta = await repo.upsert_metadata("AAA-001")
    assert library.id and meta.id
    async with repo._session() as session:
        for name in ("a", "b"):
            session.add(
                MediaFile(
                    path=f"/lib/{name}.mp4",
                    path_key=f"/lib/{name}.mp4",
                    library_id=library.id,
                    metadata_id=meta.id,
                    stereo_format=StereoFormat.NONE,
                )
            )
        await session.commit()
    first, second = sorted(m.id or 0 for m in await _all(repo, MediaFile))

    await repo.delete_media_file(first)
    await repo.batch_delete_media_files([second])
    assert await _all(repo, MediaFile) == []
    await _restore_all(repo, "media_delete")

    assert sorted((m.path, m.metadata_id) for m in await _all(repo, MediaFile)) == [
        ("/lib/a.mp4", meta.id),
        ("/lib/b.mp4", meta.id),
    ]


async def test_program_cleanup_of_file_records_is_not_recorded(repo: Repository) -> None:
    library = await repo.create_library(name="库", path="/lib")
    assert library.id
    async with repo._session() as session:
        session.add(MediaFile(path="/lib/a.mp4", path_key="/lib/a.mp4", library_id=library.id))
        await session.commit()
    [media] = await _all(repo, MediaFile)
    await repo.delete_media_file(media.id or 0, record=False)
    assert (await repo.list_undo_records(kind="media_delete"))[1] == 0


async def test_deleted_tasks_come_back_stopped(repo: Repository) -> None:
    task = await repo.create_task(TaskType.SCRAPE, {"numbers": ["AAA-001"]})
    assert task.id
    group_id = task.group_id
    assert await repo.delete_tasks([task.id]) == 1
    await repo.prune_empty_task_groups({group_id} if group_id else set())

    [result] = await _restore_all(repo, "task_delete")

    [back] = await _all(repo, Task)
    assert back.status == TaskStatus.FAILED and result.notes
    assert back.group_id in {g.id for g in await _all(repo, TaskGroup)} | {None}
