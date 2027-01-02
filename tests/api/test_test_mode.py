"""/test-mode: 账本状态、全部撤回、保留改动并清空."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.api.routes import test_mode as test_mode_routes
from amane.db.models import TaskStatus, TaskType
from amane.library import fsops
from amane.library.journal import get_journal
from amane.library.rules import UNDO_DIRNAME
from tests.helpers import requires_symlink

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


async def _seen(client: AsyncClient) -> dict[str, int]:
    """(fork) 状态页上看到的账本."""
    return {"through_seq": (await client.get("test-mode")).json()["through_seq"]}


async def _listed(client: AsyncClient) -> dict[str, list[str]]:
    """(fork) 状态页上列出的残留 (没有时给一个不存在的占位)."""
    found = [r["path"] for r in (await client.get("test-mode")).json()["residues"]]
    return {"paths": found or ["-"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_status_reflects_journal_and_switch(client: AsyncClient, safe_path: Path) -> None:
    empty = (await client.get("test-mode")).json()
    assert empty == {
        "enabled": False,
        "entries": 0,
        "libraries": [],
        "storage_bytes": 0,
        "undo_held": False,
        "undo_running": False,
        "residues": [],
        "through_seq": 0,
    }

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

    first = await client.post("test-mode/undo", json=await _seen(client))
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.TEST_MODE_UNDO

    assert (await client.post("test-mode/undo", json=await _seen(client))).status_code == 409
    assert (await client.get("test-mode")).json()["undo_running"] is True
    assert (await client.post("test-mode/commit", json=await _seen(client))).status_code == 409
    assert (root / UNDO_DIRNAME).is_dir()  # 被拒绝的清空没有动存放处


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "task_type",
    [TaskType.ORGANIZE, TaskType.SCRAPE, TaskType.RESCRAPE, TaskType.DELETE, TaskType.REFRESH, TaskType.FILE_MARKS],
)
async def test_undo_rejected_while_other_tasks_queued(
    client: AsyncClient, repo: Repository, safe_path: Path, stop_worker: None, task_type: TaskType
) -> None:
    """排队中的整理 / 刮削 / 删除 / 刷新会在撤回前后动同一批文件: 先暂停或清空队列, 撤回返回 409."""
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)
    for task in await repo.list_tasks(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING)):
        assert task.id is not None
        await repo.delete_task(task.id)
    await repo.create_task(task_type=task_type, payload={})

    resp = await client.post("test-mode/undo", json=await _seen(client))
    assert resp.status_code == 409
    assert "任务队列" in resp.json()["detail"]
    assert "更新文件标记" in resp.json()["detail"]
    assert video.exists() is False


@pytest.mark.asyncio(loop_scope="function")
async def test_commit_rejected_while_file_marks_queued(
    client: AsyncClient, repo: Repository, safe_path: Path, stop_worker: None
) -> None:
    """排队中的更新文件标记写盘会被记账: 清空记录前必须先等它做完 (409)."""
    root = safe_path / "lib"
    await _library_with_video(client, root)
    for task in await repo.list_tasks(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING)):
        assert task.id is not None
        await repo.delete_task(task.id)
    await repo.create_task(task_type=TaskType.FILE_MARKS, payload={"media_file_id": 1})

    bodies = {"test-mode/commit": {"through_seq": 0}, "test-mode/clear-residues": {"paths": ["x"]}}
    for url, body in bodies.items():
        resp = await client.post(url, json=body)
        assert resp.status_code == 409
        assert "更新文件标记" in resp.json()["detail"]


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_task_restores_file_end_to_end(client: AsyncClient, repo: Repository, safe_path: Path) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)
    assert not video.exists()

    task_id = (await client.post("test-mode/undo", json=await _seen(client))).json()["task_id"]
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

    committed = await client.post("test-mode/commit", json=await _seen(client))

    assert committed.status_code == 200
    assert committed.json() == {"removed_stores": 1, "orphans": []}
    assert not (root / UNDO_DIRNAME).exists()
    assert (await client.get("test-mode")).json()["entries"] == 0
    # 清空后没有可撤回的记录.
    assert (await client.post("test-mode/undo", json=await _seen(client))).status_code == 409


def _residue(root: Path, name: str = "7-abcdef12") -> Path:
    slot = root / UNDO_DIRNAME / name
    slot.mkdir(parents=True)
    (slot / "old.mp4").write_bytes(b"12345")
    return slot


@pytest.mark.asyncio(loop_scope="function")
async def test_status_lists_residue_stores_missing_from_journal(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)  # 账本记着的存放目录不算残留
    residue = _residue(root)

    status = (await client.get("test-mode")).json()

    assert status["residues"] == [{"path": str(residue), "bytes": 5}]


@pytest.mark.asyncio(loop_scope="function")
async def test_residues_survive_commit_and_clear_removes_only_unrecorded(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    fsops.remove(video, library_root=root)
    residue = _residue(root)

    cleared = await client.post("test-mode/clear-residues", json=await _listed(client))  # 账本里的那份原件不动

    assert cleared.status_code == 200
    assert cleared.json() == {"removed": 1, "failed": []}
    assert not residue.exists()
    assert any((root / UNDO_DIRNAME).rglob("ABC-001.mp4"))
    assert (await client.get("test-mode")).json()["residues"] == []

    # 清空记录之后账本不再记得存放目录, 没删净的残留仍能在状态里看到并清掉.
    stray = _residue(root, "8-0a0b0c0d")
    assert (await client.post("test-mode/commit", json=await _seen(client))).status_code == 200
    assert [r["path"] for r in (await client.get("test-mode")).json()["residues"]] == [str(stray)]
    assert (await client.post("test-mode/clear-residues", json=await _listed(client))).json()["removed"] == 1
    assert not (root / UNDO_DIRNAME).exists()


@requires_symlink
@pytest.mark.asyncio(loop_scope="function")
async def test_clear_residues_refuses_symlinks_and_is_blocked_by_running_undo(
    client: AsyncClient, repo: Repository, safe_path: Path, stop_worker: None
) -> None:
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    outside = safe_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = root / UNDO_DIRNAME / "9-00000000"
    link.parent.mkdir()
    link.symlink_to(outside, target_is_directory=True)
    assert (await client.get("test-mode")).json()["residues"] == []
    assert (await client.post("test-mode/clear-residues", json=await _listed(client))).json() == {
        "removed": 0,
        "failed": [],
    }
    assert (outside / "keep.txt").read_text() == "keep"

    get_journal().set_active(True)
    fsops.remove(video, library_root=root)
    assert (await client.post("test-mode/undo", json=await _seen(client))).status_code == 202
    assert (await client.post("test-mode/clear-residues", json=await _listed(client))).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_status_and_clear_agree_on_stores_of_failed_preserve(client: AsyncClient, safe_path: Path) -> None:
    """明确失败的 PRESERVE 留下的空存放目录: 状态不列为残留, 清除接口也不删, 两边范围一致."""
    root = safe_path / "lib"
    await _library_with_video(client, root)
    journal = get_journal()
    journal.set_active(True)
    target = root / "a" / "ABC-001.mp4"
    seq, stored = journal.begin_preserve(
        target, library_root=root, is_dir=False, store=lambda n: fsops.undo_store(target, n, root)
    )
    stored.parent.mkdir(parents=True)
    journal.done(seq, ok=False)

    assert (await client.get("test-mode")).json()["residues"] == []
    assert (await client.post("test-mode/clear-residues", json=await _listed(client))).json() == {
        "removed": 0,
        "failed": [],
    }
    assert stored.parent.is_dir()


@pytest.mark.asyncio(loop_scope="function")
async def test_config_switch_toggles_journal_and_status(client: AsyncClient) -> None:
    """test_mode.enabled: 经 PATCH /config 修改后, 账本的启用状态与 /test-mode 的 enabled 随之改变."""
    seen: dict[bool, tuple[bool, bool]] = {}
    for enabled in (True, False):
        resp = await client.patch("config", json={"test_mode": {"enabled": enabled}})
        assert resp.status_code == 200
        seen[enabled] = (get_journal().active, (await client.get("test-mode")).json()["enabled"])
    assert seen == {True: (True, True), False: (False, False)}


@pytest.mark.asyncio(loop_scope="function")
async def test_changes_after_confirming_are_left_alone(client: AsyncClient, safe_path: Path, stop_worker: None) -> None:
    """(fork) 确认之后账本又有新记录, 或多了残留: 不撤回、不清空, 只删列过的残留."""
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    get_journal().set_active(True)
    seen = await _seen(client)
    listed = _residue(root)
    paths = await _listed(client)
    fsops.remove(video, library_root=root)
    later = _residue(root, "8-0a0b0c0d")

    for url in ("test-mode/undo", "test-mode/commit"):
        assert (await client.post(url, json=seen)).status_code == 409
    assert (await client.post("test-mode/clear-residues", json=paths)).json()["removed"] == 1
    assert not listed.exists() and later.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_commit_keeps_what_was_recorded_after_the_check(
    client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 核对之后、删除之前又记了一笔 (并发写 NFO 等): 那一笔和它的原件不删."""
    root = safe_path / "lib"
    _library_id, video = await _library_with_video(client, root)
    other = root / "late.nfo"
    other.write_text("late", encoding="utf-8")
    journal = get_journal()
    journal.set_active(True)
    fsops.remove(video, library_root=root)
    body = await _seen(client)
    real = test_mode_routes.commit_journal

    def late(*args: Any) -> Any:
        fsops.remove(other, library_root=root)
        return real(*args)

    monkeypatch.setattr(test_mode_routes, "commit_journal", late)
    assert (await client.post("test-mode/commit", json=body)).status_code == 200

    [left] = journal.entries()
    assert left.seq > body["through_seq"]
    assert (await client.get("test-mode")).json()["storage_bytes"] == len(b"late")
