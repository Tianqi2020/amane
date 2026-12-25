"""(fork) 总判定的两处说法, 和空库目录第一次不记清单."""

from pathlib import Path

import pytest

from amane import task_outcome
from amane.db import Repository
from amane.db.models import TaskType
from amane.handlers.protocol import TaskResult
from amane.library import LibraryScan
from amane.scheduler.catch_up import CatchUp, Listing


def test_one_unreadable_subfolder_is_not_a_failed_scan() -> None:
    result = TaskResult(True, result={"entries": 0, "dirs": 0, "skipped_dirs": 1})
    task_outcome.apply(TaskType.SCAN_INVALID, {}, result)
    assert result.success and result.warnings


def test_delete_of_held_films_says_why() -> None:
    result = TaskResult(True, result={"deleted": 0, "failed": 2, "held_failed": 2})
    task_outcome.apply(TaskType.DELETE, {}, result)
    assert not result.success and "暂停处理" in (result.error or "") and "删除出错" not in (result.error or "")


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_first_listing_is_not_recorded(repo: Repository, tmp_path: Path) -> None:
    library = await repo.create_library(name="甲", path=str(tmp_path / "lib"))
    assert library.id is not None
    registered: list[Path] = []

    async def register(path: Path, library_id: int) -> None:
        registered.append(path)

    service = CatchUp(repo, tmp_path / "data", register)
    root = str(tmp_path / "lib")
    await service.observe(library.id, root, Listing([], [], True), LibraryScan())  # 盘没挂上
    fresh = CatchUp(repo, tmp_path / "data", register)
    await fresh.observe(library.id, root, Listing([str(Path(root) / "ABC-001.mp4")], [], False), LibraryScan())
    assert registered == []
