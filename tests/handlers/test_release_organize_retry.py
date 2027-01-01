"""(fork) 撤掉片长待审后整理没排上: 记下来再排; 启动时不自己排整理, 只进告警栏."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane import failures
from amane.app.alerts import AlertBoard
from amane.config import VideoInfoConfig
from amane.db.models import MediaFileStatus, TaskStatus, TaskType
from amane.handlers import duration_review, release_retry
from amane.handlers.duration_review import check_durations, restore_held_organize, retry_released

if TYPE_CHECKING:
    from amane.db.repository import Repository

DEFAULT = VideoInfoConfig()


@pytest_asyncio.fixture
async def board(tmp_path: Path):
    board = AlertBoard()
    duration_review._left_to_user.clear()  # 进程级记录: 同一进程里别的用例留下的文件号会冒进告警
    failures.bind(board)
    release_retry.configure(tmp_path)
    yield board
    failures.bind(None)
    release_retry.configure(None)


async def _held_file(repo: Repository, root: Path, *, auto_organize: bool = True) -> int:
    library = await repo.create_library(name="t", path=str(root), auto_organize=auto_organize)
    meta = await repo.upsert_metadata(number="TEST-001", title="t", runtime=120)
    assert library.id is not None
    media = await repo.create_media_file(
        library.id,
        path=str(root / "TEST-001.mp4"),
        metadata_id=meta.id,
        duration=60.0 * 60,
        status=MediaFileStatus.SCRAPED,
    )
    assert media.id is not None
    return media.id


async def _organize_tasks(repo: Repository):
    return await repo.list_tasks(task_types=(TaskType.ORGANIZE,))


@pytest.mark.asyncio
async def test_failed_release_is_remembered_and_queued_later(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    media_id = await _held_file(repo, tmp_path)
    await check_durations(repo, DEFAULT)  # 60 分钟对 120 分钟: 挂待审
    real = repo.enqueue_organize

    async def busy(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(repo, "enqueue_organize", busy)
    monkeypatch.setattr(release_retry, "schedule", lambda _retry: None)
    wide = VideoInfoConfig(duration_tolerance_percent=100, duration_tolerance_minutes=600)
    summary = await check_durations(repo, wide)

    assert summary.cleared_files == [media_id]
    assert release_retry.pending() == [media_id]
    assert [a.params["reason"] for a in board.items()] != []
    release_retry.configure(tmp_path)  # 重启
    assert release_retry.pending() == [media_id]

    monkeypatch.setattr(repo, "enqueue_organize", real)
    assert await retry_released(repo)
    assert [t.payload["media_file_ids"] for t in await _organize_tasks(repo)] == [[media_id]]
    assert release_retry.pending() == []
    assert board.items() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False], ids=["manual", "auto"])
async def test_startup_never_queues_organize(repo: Repository, tmp_path: Path, board: AlertBoard, manual: bool) -> None:
    media_id = await _held_file(repo, tmp_path)
    payload = {"library_id": 1, "media_file_ids": [media_id], "skip_organized": not manual}
    task = await repo.create_task(TaskType.ORGANIZE, payload)
    assert task.id is not None
    conflict = {"path": str(tmp_path / "TEST-001.mp4"), "target": "", "reason": "identity_unconfirmed"}
    assert await repo.claim_next_task() is not None  # 只有运行中的任务记得上结果
    assert await repo.complete_task(task.id, {"type": "organize", "conflicts": [conflict]})

    assert await restore_held_organize(repo) == 1

    assert [t.status for t in await _organize_tasks(repo)] == [TaskStatus.DONE]
    [alert] = board.items()
    assert "1 个文件" in alert.params["title"]
    assert "TEST-001" in alert.params["reason"]
    assert "整理落盘" in alert.params["hint"]


@pytest.mark.asyncio
async def test_release_with_auto_organize_off_only_tells_the_user(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    media_id = await _held_file(repo, tmp_path, auto_organize=False)
    await check_durations(repo, DEFAULT)
    wide = VideoInfoConfig(duration_tolerance_percent=100, duration_tolerance_minutes=600)

    summary = await check_durations(repo, wide)

    assert summary.cleared_files == [media_id]
    assert await _organize_tasks(repo) == []
    assert ["TEST-001" in a.params["reason"] for a in board.items()] == [True]


@pytest.mark.asyncio
async def test_retry_respects_the_switch_turned_off_meanwhile(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    media_id = await _held_file(repo, tmp_path, auto_organize=False)
    release_retry.remember([media_id])

    assert await retry_released(repo) == []

    assert await _organize_tasks(repo) == []
    assert release_retry.pending() == []
    assert ["TEST-001" in a.params["reason"] for a in board.items()] == [True]
