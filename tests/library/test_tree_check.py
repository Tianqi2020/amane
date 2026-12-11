"""预览与执行之间的复核 (``tree_check``): 文件 ID、读不到的目录、压缩包."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from amane.library.cleanup.tree_check import SnapshotUnreadable, file_refusal, snapshot_tree, tree_refusal


def _write(path: Path, content: bytes = b"0123456789") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _swap_keeping_size_and_mtime(path: Path) -> None:
    st = path.stat()
    replacement = path.with_name(path.name + ".swap")
    replacement.write_bytes(b"x" * st.st_size)
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    replacement.replace(path)


class TestFileRefusal:
    def test_same_file_passes(self, tmp_path: Path) -> None:
        target = _write(tmp_path / "a.nfo")
        st = target.stat()
        assert file_refusal(target, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino) is None

    def test_other_file_with_same_size_and_mtime_is_refused_by_file_id(self, tmp_path: Path) -> None:
        target = _write(tmp_path / "a.nfo")
        st = target.stat()
        _swap_keeping_size_and_mtime(target)
        assert file_refusal(target, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=None) is None
        refusal = file_refusal(target, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino)
        assert refusal is not None
        assert "文件 ID" in refusal


class TestSnapshot:
    def test_unreadable_directory_raises_instead_of_returning_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path / "w" / "sub" / "a.jpg")
        real_scandir = os.scandir

        def failing(path: str | os.PathLike[str] = ".") -> object:
            if Path(path).name == "sub":
                raise PermissionError(13, "denied", str(path))
            return real_scandir(path)

        monkeypatch.setattr("amane.library.cleanup.tree_check.os.scandir", failing)

        with pytest.raises(SnapshotUnreadable, match="目录读不到"):
            snapshot_tree(tmp_path / "w")

    def test_unreadable_child_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(tmp_path / "w" / "a.jpg")
        real_lstat = Path.lstat

        def failing(self: Path) -> os.stat_result:
            if self.name == "a.jpg":
                raise PermissionError(13, "denied", str(self))
            return real_lstat(self)

        monkeypatch.setattr(Path, "lstat", failing)

        with pytest.raises(SnapshotUnreadable, match="子项读不到"):
            snapshot_tree(tmp_path / "w")

    def test_swapped_file_inside_the_tree_is_refused_by_file_id(self, tmp_path: Path) -> None:
        _write(tmp_path / "w" / "a.jpg")
        snapshot = snapshot_tree(tmp_path / "w")
        assert tree_refusal(tmp_path / "w", snapshot=snapshot, film_extensions=frozenset()) is None

        _swap_keeping_size_and_mtime(tmp_path / "w" / "a.jpg")

        refusal = tree_refusal(tmp_path / "w", snapshot=snapshot, film_extensions=frozenset())
        assert refusal is not None
        assert "另一个文件" in refusal


@pytest.mark.parametrize("name", ["a.rar", "A.ZIP", "a.7z", "a.7z.001", "a.r00", "a.z01"])
def test_archive_appearing_after_preview_is_refused(tmp_path: Path, name: str) -> None:
    _write(tmp_path / "w" / "a.jpg")
    snapshot = snapshot_tree(tmp_path / "w")
    _write(tmp_path / "w" / name)

    # 快照不记它, 但即使快照缺省 (超过上限) 也要按规则拒绝.
    for snap in (snapshot, None):
        refusal = tree_refusal(tmp_path / "w", snapshot=snap, film_extensions=frozenset())
        assert refusal is not None
        assert "压缩包" in refusal


@pytest.mark.parametrize("name", ["a.download", "a.!sync", "a.jc!", "a.dctmp"])
def test_new_download_extensions_are_refused(tmp_path: Path, name: str) -> None:
    _write(tmp_path / "w" / "a.jpg")
    _write(tmp_path / "w" / name, b"")

    refusal = tree_refusal(tmp_path / "w", snapshot=None, film_extensions=frozenset())

    assert refusal is not None
    assert "下载" in refusal
