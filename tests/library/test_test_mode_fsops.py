"""测试模式的账本与写盘原语: 关闭时直通, 开启时记账、保全、可撤回."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from amane.library import fsops
from amane.library.journal import ChangeJournal, JournalOp, fingerprint_of, get_journal, set_journal
from amane.library.rules import UNDO_DIRNAME
from amane.library.undo import UndoStatus, commit_journal, undo_fs_entry
from tests.helpers import tree_snapshot


@pytest.fixture
def inactive_journal(tmp_path: Path):
    """路径存在但开关关闭的账本: 原语必须直通, 且不写任何文件."""
    journal = ChangeJournal(tmp_path / "_journal" / "journal.jsonl")
    previous = set_journal(journal)
    yield journal
    set_journal(previous)


def _undo_all(journal: ChangeJournal) -> list[UndoStatus]:
    return [undo_fs_entry(entry).status for entry in reversed(journal.effective_entries())]


# --- 账本本身 ---


def test_journal_survives_restart_and_continues_seq(test_mode_journal: ChangeJournal) -> None:
    seq = test_mode_journal.begin(JournalOp.MKDIR, path="/x/a")
    test_mode_journal.done(seq)
    pending = test_mode_journal.begin(JournalOp.RMDIR, path="/x/b")

    reopened = ChangeJournal(test_mode_journal.path)
    entries = reopened.entries()
    assert [(e.seq, e.op, e.done) for e in entries] == [(1, JournalOp.MKDIR, True), (2, JournalOp.RMDIR, False)]
    assert reopened.begin(JournalOp.MKDIR, path="/x/c") == pending + 1


def test_journal_skips_torn_last_line(test_mode_journal: ChangeJournal) -> None:
    seq = test_mode_journal.begin(JournalOp.MKDIR, path="/x/a")
    test_mode_journal.done(seq)
    assert test_mode_journal.path is not None
    with test_mode_journal.path.open("ab") as f:
        f.write(b'{"t": "begin", "seq": 2, "ts": "x", "op": "mk')  # 进程在写到一半时被杀

    assert [e.seq for e in ChangeJournal(test_mode_journal.path).entries()] == [1]


def test_journal_inactive_without_path_or_switch(tmp_path: Path) -> None:
    assert ChangeJournal(None).active is False
    journal = ChangeJournal(tmp_path / "j.jsonl")
    assert journal.active is False
    journal.set_active(True)
    assert journal.active is True
    assert ChangeJournal(None).entries() == []


def test_journal_retain_keeps_selected_and_removes_empty_file(test_mode_journal: ChangeJournal) -> None:
    for name in "abc":
        test_mode_journal.done(test_mode_journal.begin(JournalOp.MKDIR, path=f"/x/{name}"))
    test_mode_journal.retain(lambda entries: [e for e in entries if e.path == "/x/b"])
    assert [e.path for e in test_mode_journal.entries()] == ["/x/b"]
    assert test_mode_journal.entries()[0].done is True
    test_mode_journal.clear()
    assert test_mode_journal.path is not None and not test_mode_journal.path.exists()


def test_task_id_is_recorded(test_mode_journal: ChangeJournal) -> None:
    test_mode_journal.task_id_source = lambda: 42
    test_mode_journal.begin(JournalOp.MKDIR, path="/x/a")
    assert test_mode_journal.entries()[0].task_id == 42


# --- 关闭时直通 ---


def test_primitives_pass_through_when_inactive(inactive_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    fsops.mkdir(root / "a" / "b", library_root=root)
    src = root / "a" / "src.txt"
    fsops.create(src, lambda: src.write_text("x"), library_root=root)
    dst = root / "a" / "b" / "dst.txt"
    fsops.move(src, dst, library_root=root)
    fsops.remove(dst, library_root=root)
    fsops.remove(dst, library_root=root, missing_ok=True)
    fsops.rmdir(root / "a" / "b", library_root=root)

    # 关闭时删除也不永久: 同卷改名进回收目录 (``.amane_trash``), 其余原语直通.
    snapshot = tree_snapshot(root)
    assert {name for name in snapshot["dirs"] if not name.startswith(".amane_trash")} == {"a"}
    assert [name for name in snapshot["files"] if name.startswith(".amane_trash") and name.endswith("a/b/dst.txt")]
    assert not [name for name in snapshot["files"] if not name.startswith(".amane_trash")]
    assert inactive_journal.path is not None and not inactive_journal.path.exists()
    assert not (root / UNDO_DIRNAME).exists()
    with pytest.raises(FileNotFoundError):
        fsops.remove(dst, library_root=root)
    with pytest.raises(OSError, match=r".*"):
        fsops.rmdir(root / "missing", library_root=root)
    assert fsops.preserve_existing(root / "a") is False


# --- 开启时: 每个原语与它的撤回 ---


def test_mkdir_records_each_new_level_and_undo_removes_empty(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    (root / "a").mkdir()
    before = tree_snapshot(root)
    fsops.mkdir(root / "a" / "b" / "c", library_root=root)

    assert [e.path for e in test_mode_journal.entries()] == [str(root / "a" / "b"), str(root / "a" / "b" / "c")]
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE, UndoStatus.UNDONE]
    assert tree_snapshot(root) == before


def test_mkdir_undo_skips_non_empty_dir(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    fsops.mkdir(root / "a", library_root=root)
    (root / "a" / "mine.txt").write_text("user file")

    (outcome,) = (undo_fs_entry(e) for e in test_mode_journal.effective_entries())
    assert outcome.status is UndoStatus.SKIPPED
    assert (root / "a" / "mine.txt").read_text() == "user file"


@pytest.mark.parametrize(
    ("relative", "kwargs", "error"),
    [
        pytest.param("", {"exist_ok": True}, None, id="exists-ok"),
        pytest.param("", {"exist_ok": False}, FileExistsError, id="exists-not-ok"),
        pytest.param("x/y", {"parents": False}, FileNotFoundError, id="no-parent"),
    ],
)
def test_mkdir_keeps_pathlib_errors(
    test_mode_journal: ChangeJournal,
    tmp_path: Path,
    relative: str,
    kwargs: dict[str, Any],
    error: type[Exception] | None,
) -> None:
    target = tmp_path / relative if relative else tmp_path
    if error is None:
        fsops.mkdir(target, **kwargs)
    else:
        with pytest.raises(error):
            fsops.mkdir(target, **kwargs)
    assert test_mode_journal.effective_entries() == []


def test_create_undo_deletes_only_unchanged_product(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    mine, edited = root / "a.nfo", root / "b.nfo"
    fsops.create(mine, lambda: mine.write_text("amane"), library_root=root)
    fsops.create(edited, lambda: edited.write_text("amane"), library_root=root)
    edited.write_text("user edit, longer")  # 撤回前被人改过

    statuses = _undo_all(test_mode_journal)

    assert statuses == [UndoStatus.SKIPPED, UndoStatus.UNDONE]
    assert not mine.exists()
    assert edited.read_text() == "user edit, longer"


def test_create_over_existing_preserves_old_file(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    target = root / "a.nfo"
    target.write_text("original")
    before = tree_snapshot(root)

    fsops.create(target, lambda: target.write_text("new"), library_root=root)

    assert target.read_text() == "new"
    assert (root / UNDO_DIRNAME).is_dir()
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE, UndoStatus.UNDONE]
    assert tree_snapshot(root) == before


def test_create_failure_cleans_partial_and_marks_not_ok(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    target = tmp_path / "a.bin"

    def broken() -> None:
        target.write_bytes(b"partial")
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        fsops.create(target, broken)

    assert not target.exists()
    (entry,) = test_mode_journal.entries()
    assert (entry.done, entry.ok, entry.effective) == (True, False, False)


def test_create_does_not_clean_up_a_file_someone_else_made(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    target = tmp_path / "a.bin"

    def raced() -> None:
        target.write_bytes(b"theirs")
        raise FileExistsError(str(target))

    with pytest.raises(FileExistsError):
        fsops.create(target, raced)

    assert target.read_bytes() == b"theirs"


def test_remove_preserves_then_undo_restores(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / "x").mkdir(parents=True)
    victim = root / "x" / "v.mp4"
    victim.write_bytes(b"video")
    before = tree_snapshot(root)

    fsops.remove(victim, library_root=root)

    assert not victim.exists()
    (stored,) = list((root / UNDO_DIRNAME).rglob("v.mp4"))
    assert stored.read_bytes() == b"video"
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert tree_snapshot(root) == before


def test_remove_outside_library_uses_sibling_store(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    victim = tmp_path / "links" / "v.strm"
    victim.parent.mkdir()
    victim.write_text("x")
    before = tree_snapshot(tmp_path / "links")

    fsops.remove(victim)

    assert (tmp_path / "links" / UNDO_DIRNAME).is_dir()
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert tree_snapshot(tmp_path / "links") == before


def test_remove_tree_is_one_rename_and_undo_restores(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / "d" / "sub").mkdir(parents=True)
    (root / "d" / "sub" / "f.txt").write_text("1")
    (root / "d" / "g.txt").write_text("2")
    before = tree_snapshot(root)

    fsops.remove_tree(root / "d", library_root=root)

    assert [e.op for e in test_mode_journal.entries()] == [JournalOp.PRESERVE]
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert tree_snapshot(root) == before


def test_undo_preserve_skips_when_original_position_is_taken(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    victim = root / "v.mp4"
    victim.write_bytes(b"original")
    fsops.remove(victim, library_root=root)
    victim.write_bytes(b"user's new file")  # 用户在原位置放了别的东西

    (outcome,) = _undo_all(test_mode_journal)

    assert outcome is UndoStatus.SKIPPED
    assert victim.read_bytes() == b"user's new file"
    (stored,) = list((root / UNDO_DIRNAME).rglob("v.mp4"))
    assert stored.read_bytes() == b"original"


def test_undo_preserve_reports_lost_store(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    victim = root / "v.mp4"
    victim.write_bytes(b"original")
    fsops.remove(victim, library_root=root)
    next((root / UNDO_DIRNAME).rglob("v.mp4")).unlink()

    (outcome,) = _undo_all(test_mode_journal)

    assert outcome is UndoStatus.FAILED


def test_move_undo_branches(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    a, b, c = root / "a.mp4", root / "sub" / "b.mp4", root / "c.mp4"
    (root / "sub").mkdir()
    a.write_bytes(b"a")
    c.write_bytes(b"c")
    fsops.move(a, b, library_root=root)
    fsops.move(c, root / "sub" / "c.mp4", library_root=root)
    c.write_bytes(b"occupant")  # c 的原位置被占

    statuses = _undo_all(test_mode_journal)

    assert statuses == [UndoStatus.SKIPPED, UndoStatus.UNDONE]
    assert a.read_bytes() == b"a" and not b.exists()
    assert c.read_bytes() == b"occupant" and (root / "sub" / "c.mp4").read_bytes() == b"c"


def test_move_undo_skips_modified_file(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    a, b = root / "a.mp4", root / "b.mp4"
    a.write_bytes(b"a")
    fsops.move(a, b, library_root=root)
    b.write_bytes(b"edited by someone")

    (outcome,) = _undo_all(test_mode_journal)

    assert outcome is UndoStatus.SKIPPED
    assert b.read_bytes() == b"edited by someone" and not a.exists()


def test_move_failure_that_changed_nothing_is_not_effective(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        fsops.move(tmp_path / "missing", tmp_path / "dst")

    (entry,) = test_mode_journal.entries()
    assert (entry.done, entry.effective) == (True, False)


def test_unfinished_entries_follow_disk_state(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    """只有意图行 (进程在动磁盘中途退出): 按磁盘实况判断."""
    root = tmp_path / "lib"
    root.mkdir()
    half_made = root / "half.nfo"
    half_made.write_text("x")
    test_mode_journal.begin(JournalOp.CREATE, path=half_made)  # 文件已出现, 没来得及记完成
    never = root / "never.nfo"
    test_mode_journal.begin(JournalOp.CREATE, path=never)  # 什么都没发生
    moved_src, moved_dst = root / "m_src.mp4", root / "m_dst.mp4"
    moved_dst.write_bytes(b"m")
    test_mode_journal.begin(JournalOp.MOVE, path=moved_src, dest=moved_dst)  # 改名已完成
    both_src, both_dst = root / "b_src.mp4", root / "b_dst.mp4"
    both_src.write_bytes(b"1")
    both_dst.write_bytes(b"2")
    test_mode_journal.begin(JournalOp.MOVE, path=both_src, dest=both_dst)  # 复制中途退出: 两边都在

    statuses = _undo_all(test_mode_journal)

    assert statuses == [UndoStatus.SKIPPED, UndoStatus.UNDONE, UndoStatus.NOOP, UndoStatus.UNDONE]
    assert not half_made.exists()
    assert moved_src.read_bytes() == b"m"
    assert both_src.read_bytes() == b"1" and both_dst.read_bytes() == b"2"


def test_rmdir_records_and_undo_recreates(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / "empty").mkdir(parents=True)
    before = tree_snapshot(root)

    fsops.rmdir(root / "empty", library_root=root)
    with pytest.raises(OSError, match=r".*"):
        fsops.rmdir(root / "empty", library_root=root)  # 已不存在: 异常原样抛出, 且不留有效条目

    assert [e.effective for e in test_mode_journal.entries()] == [True, False]
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert tree_snapshot(root) == before


def test_rmdir_non_empty_raises_and_is_not_effective(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("1")

    with pytest.raises(OSError, match=r".*"):
        fsops.rmdir(tmp_path / "d")

    assert test_mode_journal.effective_entries() == []


def test_preserve_existing_only_when_active_and_present(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    target = tmp_path / "a.nfo"
    assert fsops.preserve_existing(target) is False
    target.write_text("old")
    assert fsops.preserve_existing(target) is True
    assert not target.exists()


def test_commit_removes_stores_and_journal(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    victim = root / "v.mp4"
    victim.write_bytes(b"x")
    fsops.remove(victim, library_root=root)

    assert commit_journal(test_mode_journal).removed_stores == 1

    assert not (root / UNDO_DIRNAME).exists()
    assert test_mode_journal.path is not None and not test_mode_journal.path.exists()
    assert not victim.exists()  # 保留改动: 原文件此后永久消失


def test_commit_refuses_to_follow_a_replaced_store(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    victim = root / "v.mp4"
    victim.write_bytes(b"x")
    fsops.remove(victim, library_root=root)
    store = root / UNDO_DIRNAME
    shutil.rmtree(store)
    store.write_text("a file, not a directory")

    with pytest.raises(OSError, match="存放处"):
        commit_journal(test_mode_journal)

    assert store.read_text() == "a file, not a directory"
    assert test_mode_journal.effective_entries() != []


def test_fingerprint_distinguishes_kinds(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"1234")
    (tmp_path / "d").mkdir()
    file_print = fingerprint_of(tmp_path / "f")
    assert file_print is not None and (file_print.kind, file_print.size) == ("file", 4)
    dir_print = fingerprint_of(tmp_path / "d")
    assert dir_print is not None and dir_print.kind == "dir"
    assert fingerprint_of(tmp_path / "nope") is None


def test_journal_file_is_valid_jsonl(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    fsops.mkdir(tmp_path / "x" / "y")
    assert test_mode_journal.path is not None
    lines = test_mode_journal.path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["t"] for line in lines] == ["begin", "done", "begin", "done"]
    assert test_mode_journal.path.stat().st_size > 0
    assert get_journal() is test_mode_journal


@pytest.mark.skipif(os.name != "nt", reason="需要大小写不敏感的文件系统")
def test_create_failure_puts_original_back_with_its_real_name(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    (root / "Movie.NFO").write_text("original")

    def broken() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        fsops.create(root / "movie.nfo", broken, library_root=root)

    assert [p.name for p in root.iterdir()] == ["Movie.NFO"]
