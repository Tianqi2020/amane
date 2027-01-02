"""测试模式撤回中途崩溃后重跑: 已放回的原件不能被后面的 CREATE 删掉; 撤回进度落盘后重跑跳过已撤回的条目."""

import asyncio
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane import task_issues
from amane.db.models import TaskType
from amane.handlers import LibraryTaskLocks, TestModeUndoHandler, TestModeUndoPayload
from amane.handlers import test_mode as test_mode_handlers
from amane.library import TrashBatch, TrashBatchKind, fsops
from amane.library.journal import ChangeJournal, JournalOp
from amane.library.trash import move_to_trash
from amane.media.nfo_backup import NfoBackupOutcome, backup_existing_nfo
from amane.utils.path import path_key
from tests.helpers import LOAD_TOLERANT_TIMEOUT, tree_snapshot, wait_until

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _undo_handler(repo: Repository) -> TestModeUndoHandler:
    return TestModeUndoHandler(repo, library_locks=LibraryTaskLocks())


def _kill_before_retain(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程在撤回收尾的 retain 之前被杀 (或 retain 抛 OSError): 账本原样不动."""

    def broken(self: ChangeJournal, select: object) -> None:
        raise OSError("killed")

    monkeypatch.setattr(ChangeJournal, "retain", broken)


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_after_crash_keeps_nfo_original_with_identical_new_nfo(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("same bytes")
    before = tree_snapshot(root)
    assert backup_existing_nfo.sync(nfo, library_root=root) is NfoBackupOutcome.BACKED_UP
    fsops.create(nfo, lambda: nfo.write_text("same bytes"), library_root=root)  # 新 NFO 与原件字节相同

    with pytest.MonkeyPatch.context() as mp:
        _kill_before_retain(mp)
        with pytest.raises(OSError, match="killed"):
            await _undo_handler(repo).handle(TestModeUndoPayload())
    assert tree_snapshot(root) == before  # 第一遍已全部撤回, 账本还在

    await _undo_handler(repo).handle(TestModeUndoPayload())

    assert nfo.read_text() == "same bytes"
    assert tree_snapshot(root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_after_crash_keeps_image_original_when_new_image_has_intent_only(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    poster = root / "poster.jpg"
    poster.write_bytes(b"old image")
    before = tree_snapshot(root)
    move_to_trash(poster, TrashBatch.start(TrashBatchKind.UNKNOWN), root)  # 旧图进回收目录
    test_mode_journal.begin(JournalOp.CREATE, path=poster, library_root=root)  # 写新图时进程被杀: 只有意图行
    poster.write_bytes(b"half")

    with pytest.MonkeyPatch.context() as mp:
        _kill_before_retain(mp)
        with pytest.raises(OSError, match="killed"):
            await _undo_handler(repo).handle(TestModeUndoPayload())
    assert poster.read_bytes() == b"old image"

    await _undo_handler(repo).handle(TestModeUndoPayload())

    assert poster.read_bytes() == b"old image"
    assert tree_snapshot(root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_keeps_new_image_when_trash_was_emptied(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """用户清空了回收目录: 旧图回不来, 此时不能把新图也删了."""
    root = tmp_path / "lib"
    root.mkdir()
    poster = root / "poster.jpg"
    poster.write_bytes(b"old image")
    trashed = move_to_trash(poster, TrashBatch.start(TrashBatchKind.UNKNOWN), root)
    fsops.create(poster, lambda: poster.write_bytes(b"new image"), library_root=root)
    trashed.unlink()

    await _undo_handler(repo).handle(TestModeUndoPayload())

    assert poster.read_bytes() == b"new image"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("crash_after", [1, 2, 3])
async def test_undo_progress_is_persisted_so_rerun_skips_finished_entries(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path, crash_after: int
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("same bytes")
    before = tree_snapshot(root)
    backup_existing_nfo.sync(nfo, library_root=root)
    fsops.create(nfo, lambda: nfo.write_text("same bytes"), library_root=root)
    marked: list[int] = []
    original = ChangeJournal.mark_undone

    def crashing(self: ChangeJournal, seq: int) -> None:
        if len(marked) >= crash_after:
            raise OSError("killed")
        original(self, seq)
        marked.append(seq)

    with pytest.MonkeyPatch.context() as mp:
        _kill_before_retain(mp)
        mp.setattr(ChangeJournal, "mark_undone", crashing)
        with pytest.raises(OSError, match="killed"):
            await _undo_handler(repo).handle(TestModeUndoPayload())
    assert [e.undone for e in ChangeJournal(test_mode_journal.path).entries()].count(True) == min(crash_after, 2)

    result = await _undo_handler(repo).handle(TestModeUndoPayload())

    assert result.result is not None and (result.result.skipped, result.result.failed) == (0, 0)
    assert tree_snapshot(root) == before
    assert test_mode_journal.entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_of_link_tree_entries_waits_for_library_locks(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    """库外条目 (链接树) 没有所属库, 撤回仍要持全部库锁, 与整理 / 删除互斥."""
    library = await repo.create_library(name="t", path=str(tmp_path / "lib"))
    assert library.id is not None
    links = tmp_path / "emby"
    links.mkdir()
    link = links / "a.strm"
    fsops.create(link, lambda: link.write_text("x"))  # library_root 为 None
    locks = LibraryTaskLocks()
    handler = TestModeUndoHandler(repo, library_locks=locks)

    async with await locks.get(library.id):
        task = asyncio.create_task(handler.handle(TestModeUndoPayload()))
        await asyncio.sleep(0.3)
        assert not task.done()
        assert link.exists()  # 别的任务持库锁期间不动链接树
    await asyncio.wait_for(task, timeout=10)

    assert not link.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_cleans_empty_dirs_off_the_event_loop(
    repo: Repository, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_loop: list[bool] = []

    def sweep(_: object) -> None:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)

    monkeypatch.setattr("amane.handlers.test_mode.sweep_undo_roots", sweep)
    await _undo_handler(repo).handle(TestModeUndoPayload())

    assert on_loop == [False]


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_while_undoing_an_entry_records_it(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q610) 撤回一条做到一半取消: 做完并从账本里去掉, 没动手的原样留下."""
    root = tmp_path / "lib"
    root.mkdir()
    files = [root / "a.jpg", root / "b.jpg"]
    for file in files:
        fsops.create(file, partial(file.write_bytes, b"new"), library_root=root)
    entered, release = threading.Event(), threading.Event()
    real = test_mode_handlers.undo_fs_entry

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        return real(*args, **kwargs)

    monkeypatch.setattr(test_mode_handlers, "undo_fs_entry", blocked)
    task = asyncio.create_task(_undo_handler(repo).handle(TestModeUndoPayload()))
    await wait_until(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)

    assert task.cancelled()
    left = [file for file in files if file.exists()]
    assert len(left) == 1
    assert [e.path for e in test_mode_journal.entries()] == [str(left[0])]


@pytest.mark.parametrize(
    ("other", "fail", "done"),
    [
        ("before", False, False),  # 视频之后还有条目要撤: 记取消
        ("after", False, True),  # 视频是最后一个单元: 按完成记
        (None, False, True),
        ("after", True, False),  # 最后一个单元没撤成: 照记取消
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_while_moving_the_video_back_still_restores_db_path(
    repo: Repository,
    test_mode_journal: ChangeJournal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    other: str | None,
    fail: bool,
    done: bool,
) -> None:
    """(Q610) 挪回视频和改回库里路径是一个单元; 撤过的条目连同收尾一起做完, 取消切不开."""
    root = tmp_path / "lib"
    src, dest = root / "a" / "V.mp4", root / "b" / "V.mp4"
    src.parent.mkdir(parents=True)
    dest.parent.mkdir()
    src.write_bytes(b"video")
    library = await repo.create_library(name="t", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(src))
    assert media.id is not None
    extra = root / "x.jpg"

    def create_extra() -> None:
        fsops.create(extra, partial(extra.write_bytes, b"new"), library_root=root)

    if other == "before":  # 账本倒序撤回: 先记的后撤
        create_extra()
    fsops.move(src, dest, library_root=root)
    seq = test_mode_journal.begin(
        JournalOp.MEDIA_PATH, path=src, dest=dest, library_root=root, media_file_id=media.id, library_id=library.id
    )
    await repo.update_media_file_path(media.id, str(dest))
    test_mode_journal.done(seq, ok=True)
    if other == "after":
        create_extra()

    entered, release = threading.Event(), threading.Event()
    real = test_mode_handlers.undo_fs_entry

    def blocked(entry, *args):
        if entry.op is not JournalOp.MOVE:
            return real(entry, *args)
        entered.set()
        release.wait(LOAD_TOLERANT_TIMEOUT)
        if fail:
            raise OSError("share gone")
        return real(entry, *args)

    restored: list[str] = []
    noted: list[str] = []

    class Discards:
        async def after_test_undo(self, paths: set[str]) -> None:
            restored.extend(paths)

    async def record(_directory: Path, moves, _data_dir=None) -> bool:
        noted.extend(move.restored_to for move in moves)
        return True

    monkeypatch.setattr(test_mode_handlers, "undo_fs_entry", blocked)
    monkeypatch.setattr(test_mode_handlers, "record_restored", record)
    handler = TestModeUndoHandler(repo, library_locks=LibraryTaskLocks(), discard_restore=cast("Any", Discards()))
    payload = TestModeUndoPayload()
    task = asyncio.create_task(task_issues.run_collecting(handler, payload))
    await wait_until(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)

    assert task.cancelled() is not done
    row = await repo.get_media_file(media.id)
    assert row is not None
    if fail:
        assert dest.exists() and row.path == str(dest)
        partial_result = handler.failure_result(payload)
        assert partial_result is not None and partial_result.failed == 1
        return
    assert src.exists() and not dest.exists()
    assert row.path == str(src)
    left = [e.path for e in test_mode_journal.entries()]
    assert left == ([str(extra)] if other == "before" else [])
    assert path_key(src) in restored
    assert noted == [str(src)]
    if done:
        outcome = task.result()
        assert [w.code for w in outcome.warnings] == ["cancel_too_late"]
        assert [f.task_type for f in outcome.followups] == [TaskType.REFRESH]
        assert handler.failure_result(payload) is None
    else:
        partial_result = handler.failure_result(payload)
        assert partial_result is not None and partial_result.undone == 2


class _RestoredSpy:
    def __init__(self) -> None:
        self.paths: set[str] = set()

    async def after_test_undo(self, paths: set[str]) -> None:
        self.paths |= paths


@pytest.mark.asyncio(loop_scope="function")
async def test_resumed_undo_finishes_entries_left_unfinished(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q610) 上次撤回在收尾前中断: 续撤时已撤过的条目照样交给弃置片收尾."""
    root = tmp_path / "lib"
    root.mkdir()
    file = root / "a.jpg"
    fsops.create(file, partial(file.write_bytes, b"new"), library_root=root)
    with monkeypatch.context() as patch:
        _kill_before_retain(patch)
        with pytest.raises(OSError, match="killed"):
            await _undo_handler(repo).handle(TestModeUndoPayload())
    assert [e.undone for e in test_mode_journal.effective_entries()] == [True]

    spy = _RestoredSpy()
    handler = TestModeUndoHandler(repo, library_locks=LibraryTaskLocks(), discard_restore=cast("Any", spy))
    await handler.handle(TestModeUndoPayload())

    assert spy.paths == {path_key(file)}
    assert test_mode_journal.entries() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_undo_error_midway_only_finishes_what_was_undone(
    repo: Repository, test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q610) 记账出错: 撤过的做完收尾, 没动手的留在账本, 失败结果有已撤几项."""
    root = tmp_path / "lib"
    root.mkdir()
    files = [root / "a.jpg", root / "b.jpg", root / "c.jpg"]
    for file in files:
        fsops.create(file, partial(file.write_bytes, b"new"), library_root=root)
    real = ChangeJournal.mark_undone
    calls = 0

    def broken(self: ChangeJournal, seq: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        real(self, seq)

    monkeypatch.setattr(ChangeJournal, "mark_undone", broken)
    spy = _RestoredSpy()
    handler = TestModeUndoHandler(repo, library_locks=LibraryTaskLocks(), discard_restore=cast("Any", spy))
    payload = TestModeUndoPayload()
    with pytest.raises(OSError, match="disk full"):
        await handler.handle(payload)

    assert spy.paths == {path_key(files[2]), path_key(files[1])}
    assert [e.path for e in test_mode_journal.entries()] == [str(files[0])]
    report = handler.failure_result(payload)
    assert report is not None and report.undone == 2
