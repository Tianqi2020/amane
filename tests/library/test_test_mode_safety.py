"""测试模式的数据安全回归: 账本半行、同路径多次改动的撤回配对、清空的原子性、写盘原语的失败语义、指纹."""

import errno
import os
import shutil
from pathlib import Path

import pytest

from amane.library import fsops
from amane.library import journal as journal_module
from amane.library import undo as undo_module
from amane.library.journal import ChangeJournal, JournalOp, fingerprint_of
from amane.library.rules import UNDO_DIRNAME
from amane.library.undo import UndoStatus, commit_journal, plan_undo, undo_fs_entry
from amane.utils.path import link_target
from tests.helpers import requires_symlink, tree_snapshot


def _undo_all(journal: ChangeJournal) -> list[UndoStatus]:
    """与撤回任务一致: 先按整张账本算出跳过原因, 再倒序逐条撤回."""
    entries = journal.effective_entries()
    blocked = plan_undo(entries)
    return [undo_fs_entry(e, blocked.get(e.seq)).status for e in reversed(entries)]


def _case_insensitive(tmp_path: Path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.write_text("x")
    return (tmp_path / "caseprobe").exists()


# --- 1. 账本: 半行与 seq ---


def test_append_after_torn_line_keeps_new_entries(test_mode_journal: ChangeJournal) -> None:
    test_mode_journal.done(test_mode_journal.begin(JournalOp.MKDIR, path="/x/a"))
    assert test_mode_journal.path is not None
    with test_mode_journal.path.open("ab") as f:
        f.write(b'{"t": "begin", "seq": 2, "ts": "x", "op": "pre')  # 进程在写到一半时被杀

    restarted = ChangeJournal(test_mode_journal.path)
    restarted.set_active(True)
    preserve = restarted.begin(JournalOp.PRESERVE, path="/x/n.nfo", dest="/x/.amane_undo/2/n.nfo")
    create = restarted.begin(JournalOp.CREATE, path="/x/n.nfo")

    assert [(e.seq, e.op) for e in ChangeJournal(test_mode_journal.path).entries()] == [
        (1, JournalOp.MKDIR),
        (preserve, JournalOp.PRESERVE),
        (create, JournalOp.CREATE),
    ]


def test_append_after_torn_line_without_any_complete_line(tmp_path: Path) -> None:
    path = tmp_path / "j" / "journal.jsonl"
    path.parent.mkdir()
    path.write_bytes(b'{"t": "begin", "se')
    journal = ChangeJournal(path)
    journal.begin(JournalOp.MKDIR, path="/x/a")
    assert [e.path for e in ChangeJournal(path).entries()] == ["/x/a"]


def test_seq_is_never_reused_after_clear_and_restart(test_mode_journal: ChangeJournal) -> None:
    for name in "abc":
        test_mode_journal.done(test_mode_journal.begin(JournalOp.MKDIR, path=f"/x/{name}"))
    test_mode_journal.clear()

    restarted = ChangeJournal(test_mode_journal.path)
    assert restarted.begin(JournalOp.MKDIR, path="/x/d") > 3


def test_seq_continues_when_trailing_entries_were_discarded(test_mode_journal: ChangeJournal) -> None:
    for name in "abc":
        test_mode_journal.done(test_mode_journal.begin(JournalOp.MKDIR, path=f"/x/{name}"))
    test_mode_journal.retain(lambda entries: [e for e in entries if e.seq == 1])

    assert ChangeJournal(test_mode_journal.path).begin(JournalOp.MKDIR, path="/x/d") > 3


# --- 2. 同路径上的 PRESERVE + CREATE ---


def test_undo_does_not_delete_new_file_when_earlier_original_is_lost(
    test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("original")
    fsops.create(nfo, lambda: nfo.write_text("new by amane"), library_root=root)
    next((root / UNDO_DIRNAME).rglob("a.nfo")).unlink()  # 存放处的原件丢了

    statuses = _undo_all(test_mode_journal)

    assert statuses == [UndoStatus.SKIPPED, UndoStatus.NOOP]
    assert nfo.read_text() == "new by amane"


def test_undo_still_removes_new_file_when_original_is_present(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("original")
    fsops.create(nfo, lambda: nfo.write_text("new"), library_root=root)

    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE, UndoStatus.UNDONE]
    assert nfo.read_text() == "original"


# --- commit: 先清账本, 再删存放处 ---


def _preserved(root: Path, name: str = "v.mp4") -> Path:
    victim = root / name
    victim.write_bytes(b"x")
    fsops.remove(victim, library_root=root)
    return victim


def test_commit_clears_journal_before_touching_stores(
    test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    _preserved(root)

    def broken(self: ChangeJournal, select: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ChangeJournal, "retain", broken)
    with pytest.raises(OSError, match="disk full"):
        commit_journal(test_mode_journal)

    assert any((root / UNDO_DIRNAME).rglob("v.mp4"))  # 账本没清成功, 存放处原样
    assert test_mode_journal.effective_entries() != []


def test_commit_failure_midway_leaves_only_reported_orphans(
    test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    _preserved(root)

    def broken(path: object, *args: object, **kwargs: object) -> None:
        raise OSError("locked by another process")

    monkeypatch.setattr(undo_module, "rmtree_nofollow", broken)
    result = commit_journal(test_mode_journal)

    assert test_mode_journal.effective_entries() == []  # 账本已先清掉
    assert len(result.orphans) == 1 and UNDO_DIRNAME in result.orphans[0]
    assert any((root / UNDO_DIRNAME).rglob("v.mp4"))  # 只剩被报告的孤儿目录


def test_commit_keeps_entries_and_stores_added_after_it_read_the_journal(
    test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    _preserved(root, "old.mp4")
    real_entries = ChangeJournal.entries
    late: list[Path] = []

    def entries_then_append(self: ChangeJournal) -> list:
        result = real_entries(self)
        if not late:
            late.append(_preserved(root, "late.mp4"))  # 读取之后才追加
        return result

    monkeypatch.setattr(ChangeJournal, "entries", entries_then_append)
    commit_journal(test_mode_journal)
    monkeypatch.undo()

    remaining = test_mode_journal.effective_entries()
    assert [Path(e.path or "").name for e in remaining] == ["late.mp4"]
    assert not any((root / UNDO_DIRNAME).rglob("old.mp4"))
    assert next((root / UNDO_DIRNAME).rglob("late.mp4")).read_bytes() == b"x"
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert late[0].read_bytes() == b"x"


# --- 4. raw_move ---


def test_raw_move_does_not_copy_on_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, dest = tmp_path / "a.bin", tmp_path / "b.bin"
    source.write_bytes(b"data")

    def denied(self: Path, target: object) -> Path:
        raise PermissionError(errno.EACCES, "denied")

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("不应回退为复制")

    monkeypatch.setattr(Path, "rename", denied)
    monkeypatch.setattr(shutil, "copyfileobj", forbidden)

    with pytest.raises(PermissionError):
        fsops.raw_move(source, dest)

    assert source.read_bytes() == b"data" and not dest.exists()


def _cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename(self: Path, target: object) -> Path:
        error = OSError(errno.EXDEV, "cross-device")
        if os.name == "nt":
            error.winerror = 17  # ty: ignore[unresolved-attribute]
        raise error

    monkeypatch.setattr(Path, "rename", rename)


def test_raw_move_copies_a_file_across_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, dest = tmp_path / "a.bin", tmp_path / "b.bin"
    source.write_bytes(b"data")
    _cross_device(monkeypatch)

    fsops.raw_move(source, dest)

    assert dest.read_bytes() == b"data" and not source.exists()


def test_raw_move_refuses_directory_across_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "d"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "f.txt").write_text("1")
    _cross_device(monkeypatch)

    with pytest.raises(OSError, match=r".*"):
        fsops.raw_move(source, tmp_path / "out")

    assert (source / "sub" / "f.txt").read_text() == "1"
    assert not (tmp_path / "out").exists()


@requires_symlink
def test_raw_move_never_copies_symlink_content_across_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "real.bin"
    target.write_bytes(b"big content")
    link = tmp_path / "link.bin"
    link.symlink_to(target)
    _cross_device(monkeypatch)
    dest = tmp_path / "moved.bin"

    fsops.raw_move(link, dest)

    # Windows 的 ``readlink`` 对绝对目标带扩展长度前缀 (反斜杠加问号), 与创建时给的写法不等; 经 link_target 去前缀再比.
    assert dest.is_symlink() and link_target(dest) == target
    assert not link.is_symlink() and not os.path.lexists(link)
    assert target.read_bytes() == b"big content"


@pytest.mark.parametrize("cross_device", [False, True])
def test_raw_move_never_overwrites_existing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross_device: bool
) -> None:
    source, dest = tmp_path / "a.bin", tmp_path / "b.bin"
    source.write_bytes(b"new")
    dest.write_bytes(b"precious")
    if cross_device:
        _cross_device(monkeypatch)

    with pytest.raises(FileExistsError):
        fsops.raw_move(source, dest)

    assert source.read_bytes() == b"new" and dest.read_bytes() == b"precious"


def test_raw_move_does_not_overwrite_even_when_rename_would(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """POSIX 的 rename 会静默覆盖; 先检查目标, 不依赖平台行为."""
    source, dest = tmp_path / "a.bin", tmp_path / "b.bin"
    source.write_bytes(b"new")
    dest.write_bytes(b"precious")

    def overwriting(self: Path, target: Path) -> Path:
        self.replace(target)
        return Path(target)

    monkeypatch.setattr(Path, "rename", overwriting)

    with pytest.raises(FileExistsError):
        fsops.raw_move(source, dest)

    assert dest.read_bytes() == b"precious"


# --- 7. 大小写与存放目录名 ---


def test_undo_keeps_on_disk_name_case(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("大小写敏感的文件系统")
    root = tmp_path / "lib"
    root.mkdir()
    (root / "Poster.JPG").write_bytes(b"original")
    before = tree_snapshot(root)
    target = root / "poster.jpg"  # 模板写出的名字

    fsops.create(target, lambda: target.write_bytes(b"new"), library_root=root)
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE, UndoStatus.UNDONE]

    assert sorted(p.name for p in root.iterdir()) == ["Poster.JPG"]
    assert tree_snapshot(root) == before


def test_remove_and_move_record_the_real_on_disk_name(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("大小写敏感的文件系统")
    root = tmp_path / "lib"
    root.mkdir()
    (root / "Cover.PNG").write_bytes(b"1")
    (root / "Video.MP4").write_bytes(b"2")

    fsops.remove(root / "cover.png", library_root=root)
    fsops.move(root / "video.mp4", root / "moved.mp4", library_root=root)

    assert [Path(e.path or "").name for e in test_mode_journal.entries()] == ["Cover.PNG", "Video.MP4"]
    _undo_all(test_mode_journal)
    assert sorted(p.name for p in root.iterdir()) == ["Cover.PNG", "Video.MP4"]


def test_store_directory_never_collides_with_leftovers(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / UNDO_DIRNAME / "1").mkdir(parents=True)
    (root / UNDO_DIRNAME / "1" / "v.mp4").write_bytes(b"stale leftover")
    victim = root / "v.mp4"
    victim.write_bytes(b"mine")

    fsops.remove(victim, library_root=root)

    assert (root / UNDO_DIRNAME / "1" / "v.mp4").read_bytes() == b"stale leftover"
    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert victim.read_bytes() == b"mine"


def test_store_directory_name_is_unique_per_run(tmp_path: Path) -> None:
    names = set()
    for _ in range(2):
        journal = ChangeJournal(tmp_path / "j.jsonl")
        journal.set_active(True)
        previous = journal_module.set_journal(journal)
        try:
            victim = tmp_path / "v.mp4"
            victim.write_bytes(b"x")
            fsops.remove(victim)
            names.add(Path(journal.entries()[0].dest or "").parent.name)
        finally:
            journal_module.set_journal(previous)
        (tmp_path / "j.jsonl").unlink()
        shutil.rmtree(tmp_path / UNDO_DIRNAME)
        (tmp_path / "j.jsonl.seq").unlink(missing_ok=True)
    assert len(names) == 2


# --- 指纹: SMB 上关闭文件后 mtime 会被服务器改写 ---


def test_create_undo_ignores_mtime_drift_for_small_files(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    target = tmp_path / "a.nfo"
    fsops.create(target, lambda: target.write_text("amane"))
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 3_000_000_000_000))  # 服务器改写了写入时间

    assert _undo_all(test_mode_journal) == [UndoStatus.UNDONE]
    assert not target.exists()


def test_create_undo_detects_same_size_edit_with_restored_mtime(
    test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    target = tmp_path / "a.nfo"
    fsops.create(target, lambda: target.write_text("amane"))
    stat = target.stat()
    target.write_text("humen")  # 同长度的改动, 把 mtime 也还原
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert _undo_all(test_mode_journal) == [UndoStatus.SKIPPED]
    assert target.read_text() == "humen"


def test_large_files_use_size_and_mtime_with_tolerance(
    test_mode_journal: ChangeJournal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(journal_module, "HASH_LIMIT_BYTES", 0)
    near, far = tmp_path / "near.bin", tmp_path / "far.bin"
    for path in (near, far):
        fsops.create(path, lambda p=path: p.write_bytes(b"0123456789"))
        assert fingerprint_of(path).sha256 is None  # type: ignore[union-attr]
    # 各按自己记下的 mtime 偏移: 两个文件创建时刻可能差 1 秒以上 (CI 慢机), 共用 near 的 mtime 会让 far 落回容差内
    for path, offset in ((near, 4_000_000_000), (far, 6_000_000_000)):  # 容差内 / 容差外
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + offset))

    assert _undo_all(test_mode_journal) == [UndoStatus.SKIPPED, UndoStatus.UNDONE]
    assert far.exists() and not near.exists()


# --- create 失败时原件放回 ---


def test_create_failure_puts_preserved_original_back(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    nfo = root / "a.nfo"
    nfo.write_text("original")
    before = tree_snapshot(root)

    def broken() -> None:
        nfo.write_text("half")
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        fsops.create(nfo, broken, library_root=root)

    assert nfo.read_text() == "original"  # 与关闭测试模式时一致: 原件原样
    assert tree_snapshot(root) == before
    assert all(s is not UndoStatus.FAILED for s in _undo_all(test_mode_journal))
    assert nfo.read_text() == "original"


def test_commit_only_deletes_directories_named_like_store_slots(
    test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    undo_root = root / UNDO_DIRNAME
    precious = undo_root / "notes"  # 名字不是 {seq}-{8 位十六进制}: 账本里写成这样也不当存放目录删
    precious.mkdir(parents=True)
    (precious / "keep.txt").write_text("keep")
    seq = test_mode_journal.begin(
        JournalOp.PRESERVE, path=root / "a.mp4", dest=precious / "a.mp4", undo_root=undo_root, library_root=root
    )
    test_mode_journal.done(seq)

    commit_journal(test_mode_journal)

    assert (precious / "keep.txt").read_text() == "keep"
