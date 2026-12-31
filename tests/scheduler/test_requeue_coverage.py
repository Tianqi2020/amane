"""(fork) 被中断的任务: 每种类型要么自动续做, 要么写明为什么不续做并进告警栏; 强杀留下的 NFO 临时文件清掉."""

import asyncio
import os
import time
from pathlib import Path

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import Repository, TaskType
from amane.media.stale_tmp import remove_stale_nfo_tmps
from amane.scheduler.interrupted import TASK_NAMES, _cleanups, alert_interrupted, schedule_tmp_cleanup
from amane.scheduler.worker import NO_REQUEUE_REASONS, REQUEUE_REASONS, SHUTDOWN_ERROR


def test_every_task_type_is_listed_once() -> None:
    assert set(REQUEUE_REASONS) | set(NO_REQUEUE_REASONS) == set(TaskType)
    assert not set(REQUEUE_REASONS) & set(NO_REQUEUE_REASONS)
    assert all(NO_REQUEUE_REASONS.values()) and all(REQUEUE_REASONS.values())
    assert set(TASK_NAMES) == set(TaskType)


def test_dangerous_types_are_never_requeued() -> None:
    for kind in (
        TaskType.ORGANIZE,
        TaskType.DELETE,
        TaskType.DISCARD,
        TaskType.LEGACY_CLEANUP,
    ):
        assert kind in NO_REQUEUE_REASONS
    assert {TaskType.NFO_FIELD_SYNC, TaskType.CLOUD115_APPLY} <= set(REQUEUE_REASONS)
    # (Q556) 重启后接着做的
    assert {
        TaskType.UPSCALE,
        TaskType.POSTER_UPSCALE,
        TaskType.FILE_MARKS,
        TaskType.JAVLIBRARY_WANT,
        TaskType.JAVLIBRARY_SYNC,
        TaskType.ACTOR_PUSH,
    } <= set(REQUEUE_REASONS)


@pytest.mark.asyncio(loop_scope="function")
async def test_every_interrupted_failure_is_alerted(repo: Repository) -> None:
    board = AlertBoard()
    failures.bind(board)
    try:
        for kind in (TaskType.DELETE, TaskType.ACTOR_PUSH):
            task = await repo.create_task(kind, payload={})
            assert task.id is not None
            await repo.fail_task(task.id, error=SHUTDOWN_ERROR)
        other = await repo.create_task(TaskType.DELETE, payload={})
        assert other.id is not None
        await repo.fail_task(other.id, error="删除出错")
        assert await alert_interrupted(repo) == 2
        text = str([item.params for item in board.items()])
        assert TASK_NAMES[TaskType.DELETE] in text and TASK_NAMES[TaskType.ACTOR_PUSH] in text and "重试" in text
    finally:
        failures.bind(None)


@pytest.mark.asyncio(loop_scope="function")
async def test_an_interrupted_task_done_again_later_is_not_alerted(repo: Repository) -> None:
    """被打断后又提交过同样的任务并做完了, 旧的那条不再提示「没做完」; 载荷不同或排在它前面的不算."""
    board = AlertBoard()
    failures.bind(board)
    try:

        async def one(path: str, *, done: bool) -> int:
            task = await repo.create_task(TaskType.DELETE, payload={"path": path})
            assert task.id is not None and await repo.claim_next_task() is not None
            if done:
                assert await repo.complete_task(task.id, result={})
            else:
                assert await repo.fail_task(task.id, error=SHUTDOWN_ERROR)
            return task.id

        await one("a", done=True)
        await one("a", done=False)
        await one("a", done=False)
        other = await one("b", done=False)
        assert await alert_interrupted(repo) == 3

        await one("a", done=True)
        failures.bind(board := AlertBoard())
        assert await alert_interrupted(repo) == 1
        assert f"#{other}" in str([item.params for item in board.items()])
    finally:
        failures.bind(None)


def test_only_our_old_tmps_are_removed(tmp_path: Path) -> None:
    old = time.time() - 3600
    ours = [tmp_path / "ZZN-1.nfo.1a2b3c4d.tmp", tmp_path / "movie.nfo.00ff00ff.tmp"]
    keep = [
        tmp_path / "ZZN-1.nfo.tmp",
        tmp_path / "ZZN-1.tmp",
        tmp_path / "ZZN-1.nfo.1a2b3c4d5.tmp",
        tmp_path / "ZZN-1.nfo.notahex1.tmp",
        tmp_path / "ZZN-1.nfo",
    ]
    for path in (*ours, *keep):
        path.write_bytes(b"x")
        os.utime(path, (old, old))
    fresh = tmp_path / "ZZN-2.nfo.1a2b3c4d.tmp"
    fresh.write_bytes(b"x")

    assert sorted(remove_stale_nfo_tmps([tmp_path, tmp_path / "gone"])) == sorted(ours)
    assert all(p.exists() for p in (*keep, fresh)) and not any(p.exists() for p in ours)


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupted_sync_directory_is_cleaned(repo: Repository, tmp_path: Path) -> None:
    library = await repo.create_library("lib", str(tmp_path))
    assert library.id is not None
    meta = await repo.upsert_metadata(number="ZZN-1")
    media = await repo.create_media_file(library_id=library.id, path=str(tmp_path / "ZZN-1.mp4"))
    assert media.id is not None and meta.id is not None
    leftover = tmp_path / "ZZN-1.nfo.1a2b3c4d.tmp"
    leftover.write_bytes(b"x")
    hour_ago = time.time() - 3600
    os.utime(leftover, (hour_ago, hour_ago))
    await repo.create_task(TaskType.NFO_FIELD_SYNC, payload={"media_file_ids": [media.id]})
    assert await repo.claim_next_task() is not None

    await schedule_tmp_cleanup(repo, delay=0)
    await asyncio.gather(*list(_cleanups))

    assert not leftover.exists()
