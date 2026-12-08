"""测试模式的残留存放目录: 按目录名比对账本, 只认存放目录命名, 拒绝符号链接 / junction 等重解析点."""

import sys
from pathlib import Path

import pytest

from amane.library import fsops
from amane.library.journal import ChangeJournal
from amane.library.rules import UNDO_DIRNAME
from amane.library.undo import Residue, clear_residues, commit_journal, find_residues

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="junction 只在 Windows 上有")


def _junction(link: Path, target: Path) -> None:
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def _stray(root: Path, name: str = "7-abcdef12") -> Path:
    slot = root / UNDO_DIRNAME / name
    slot.mkdir(parents=True)
    (slot / "old.mp4").write_bytes(b"12345")
    return slot


def test_journal_recorded_via_alias_path_is_not_listed_as_residue(
    test_mode_journal: ChangeJournal, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    _junction(alias, real)
    video = alias / "a.mp4"
    video.write_bytes(b"v")
    fsops.remove(video, library_root=alias)  # 账本按别名路径记账
    entries = test_mode_journal.entries()

    assert find_residues([real], entries) == []  # 库路径用真实写法
    assert find_residues([alias], entries) == []
    stray = _stray(real, "9-0a0b0c0d")
    found = find_residues([real], entries)
    assert [r.path for r in found] == [stray]
    assert clear_residues(found).removed == 1
    assert any((real / UNDO_DIRNAME).rglob("a.mp4"))  # 账本记着的原件没被删


def test_only_slot_named_directories_are_listed_and_removed(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    notes = root / UNDO_DIRNAME / "notes"
    notes.mkdir(parents=True)
    (notes / "keep.txt").write_text("keep")
    stray = _stray(root)

    assert [r.path for r in find_residues([root], [])] == [stray]
    result = clear_residues([Residue(notes, 4), Residue(stray, 5)])
    assert result.removed == 1 and result.failed == [str(notes)]
    assert (notes / "keep.txt").read_text() == "keep"


def test_undo_root_junction_to_outside_is_neither_listed_nor_removed(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    outside = tmp_path / "outside"
    stray = outside / "5-abcdef12"
    stray.mkdir(parents=True)
    (stray / "keep.txt").write_text("keep")
    _junction(root / UNDO_DIRNAME, outside)

    assert find_residues([root], []) == []
    result = clear_residues([Residue(root / UNDO_DIRNAME / "5-abcdef12", 4)])
    assert result.removed == 0 and len(result.failed) == 1
    assert (stray / "keep.txt").read_text() == "keep"


def test_slot_junction_is_neither_listed_nor_removed(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (root / UNDO_DIRNAME).mkdir(parents=True)
    link = root / UNDO_DIRNAME / "6-00000000"
    _junction(link, outside)

    assert find_residues([root], []) == []
    assert clear_residues([Residue(link, 4)]).removed == 0
    assert (outside / "keep.txt").read_text() == "keep"


def test_commit_refuses_undo_root_junction(test_mode_journal: ChangeJournal, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    video = root / "a.mp4"
    video.write_bytes(b"v")
    fsops.remove(video, library_root=root)
    moved = tmp_path / "outside"
    (root / UNDO_DIRNAME).rename(moved)
    _junction(root / UNDO_DIRNAME, moved)

    with pytest.raises(OSError, match="存放处"):
        commit_journal(test_mode_journal)
    assert any(moved.rglob("a.mp4"))
    assert test_mode_journal.entries()
