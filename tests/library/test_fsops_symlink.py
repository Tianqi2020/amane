"""跨设备挪动符号链接: 相对目标要按新位置改写, 链接仍指向原来的文件 (Q82)."""

import errno
import os
from pathlib import Path

import pytest

from amane.library import fsops
from amane.utils.path import link_target


def _symlinks_supported(tmp_path: Path) -> bool:
    probe = tmp_path / "probe-link"
    try:
        probe.symlink_to(tmp_path)
    except OSError:
        return False
    probe.unlink()
    return True


def _force_cross_device(monkeypatch: pytest.MonkeyPatch, source: Path) -> None:
    real_rename = Path.rename

    def fake_rename(self: Path, target: Path | str) -> Path:
        if self == source:
            raise OSError(errno.EXDEV, "cross-device", str(self))
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fake_rename)


@pytest.mark.parametrize("mover", [fsops.raw_move, fsops.staged_move], ids=["raw_move", "staged_move"])
def test_cross_device_relative_symlink_still_points_to_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mover: object
) -> None:
    if not _symlinks_supported(tmp_path):
        pytest.skip("本机不能建符号链接")
    real = tmp_path / "store" / "film.mp4"
    real.parent.mkdir()
    real.write_bytes(b"x")
    src_dir = tmp_path / "a"
    src_dir.mkdir()
    source = src_dir / "film.mp4"
    source.symlink_to(Path("..") / "store" / "film.mp4")
    dest_dir = tmp_path / "b" / "deeper"
    dest_dir.mkdir(parents=True)
    dest = dest_dir / "film.mp4"
    _force_cross_device(monkeypatch, source)

    mover(source, dest)  # type: ignore[operator]

    assert not os.path.lexists(source)
    assert dest.is_symlink()
    assert not link_target(dest).is_absolute()
    assert dest.resolve() == real.resolve()


def test_absolute_symlink_target_kept(tmp_path: Path) -> None:
    if not _symlinks_supported(tmp_path):
        pytest.skip("本机不能建符号链接")
    real = tmp_path / "film.mp4"
    real.write_bytes(b"x")
    source = tmp_path / "a.mp4"
    source.symlink_to(real)
    assert fsops.rebased_link_target(source, tmp_path / "x" / "b.mp4") == link_target(source)
