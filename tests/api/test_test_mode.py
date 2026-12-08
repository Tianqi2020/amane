"""/test-mode: 账本状态、全部撤回、保留改动并清空."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskStatus, TaskType
from amane.library import fsops
from amane.library.journal import get_journal
from amane.library.rules import UNDO_DIRNAME

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _library_with_video(client: AsyncClient, root: Path) -> tuple[int, Path]:
    root.mkdir(parents=True, exist_ok=True)
    video = root / "a" / "ABC-001.mp4"
    video.parent.mkdir()
    video.write_bytes(b"video")
    created = await client.post("libraries", json={"path": str(root), "scan": False})
    assert created.status_code == 201
    return int(created.json()["id"]), video


@pytest.mark.asyncio(loop_scope="function")
async def test_status_reflects_journal_and_switch(client: AsyncClient, safe_path: Path) -> None:
    empty = (await client.get("test-mode")).json()
    assert empty == {"enabled": False, "entries": 0, "libraries": [], "storage_bytes": 0, "undo_running": False}

    root = safe_path / "lib"
    library_id, video = await _library_with_video(client, root)
    journal = get_journal()
    journal.set_active(True)
    fsops.remove(video, library_root=root)

    status = (await client.get("test-mode")).json()
    assert status["entries"] == 1
    assert status["libraries"] == [
        {"library_id": library_id, "library_name": status["libraries"][0]["library_name"], "entries": 1}
    ]
    assert status["storage_bytes"] == len(b"video")
    # 记录与开关独立: 开关关闭后记录仍在.
    journal.set_active(False)
    assert (await client.get("test-mode")).json()["entries"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_submits_one_task_and_blocks_commit(
    client: AsyncClient, repo: Repository, safe_path: Path, stop_worker: None
) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)

    first = await client.post("test-mode/undo")
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.TEST_MODE_UNDO

    assert (await client.post("test-mode/undo")).status_code == 409
    assert (await client.get("test-mode")).json()["undo_running"] is True
    assert (await client.post("test-mode/commit")).status_code == 409
    assert (root / UNDO_DIRNAME).is_dir()  # 被拒绝的清空没有动存放处


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_task_restores_file_end_to_end(client: AsyncClient, repo: Repository, safe_path: Path) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)
    assert not video.exists()

    task_id = (await client.post("test-mode/undo")).json()["task_id"]
    for _ in range(200):
        task = await repo.get_task(task_id)
        assert task is not None
        if task.status in (TaskStatus.DONE, TaskStatus.FAILED):
            break
        await asyncio.sleep(0.05)

    assert task.status is TaskStatus.DONE, task.error
    assert video.read_bytes() == b"video"
    assert task.result is not None and task.result["undone"] == 1
    assert (await client.get("test-mode")).json()["entries"] == 0
    assert not (root / UNDO_DIRNAME).exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_commit_deletes_stores_and_journal(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)

    committed = await client.post("test-mode/commit")

    assert committed.status_code == 200
    assert committed.json() == {"removed_stores": 1, "orphans": []}
    assert not (root / UNDO_DIRNAME).exists()
    assert (await client.get("test-mode")).json()["entries"] == 0
    # 清空后没有可撤回的记录.
    assert (await client.post("test-mode/undo")).status_code == 409
