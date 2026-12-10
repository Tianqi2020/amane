"""压缩包状态判断: 路径规范化、旧位置、根部可达性只判一次."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from amane.library.discard import (
    ArchiveState,
    RootProbe,
    UnreachableCause,
    check_archive,
    normalized_path_text,
)

if TYPE_CHECKING:
    from pathlib import Path

BS = chr(92)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("S:" + BS + "Up" + BS, "s:/up"),
        ("s:/UP", "s:/up"),
        (BS * 2 + "?" + BS + "S:" + BS + "Up", "s:/up"),
        (BS * 2 + "?" + BS + "UNC" + BS + "Host" + BS + "Share" + BS + "x", "//host/share/x"),
        ("/", "/"),
    ],
)
def test_normalized_path_text(value: str, expected: str) -> None:
    assert normalized_path_text(value) == expected


def test_check_archive_states(tmp_path: Path) -> None:
    root = tmp_path / "Upload"
    root.mkdir()
    present = root / "a.rar"
    present.write_bytes(b"x")

    assert check_archive(str(present), str(root)).state is ArchiveState.PRESENT
    # 不同斜杠 / 末尾分隔符 (Windows 上再加不同大小写) 的写法仍认作在根下: 缺失.
    # Linux 文件系统分大小写, 换了大小写的根目录本身不存在, 只能判不可达, 所以只在 Windows 上换大小写.
    shape = (str(root).swapcase() if sys.platform == "win32" else str(root)).replace(BS, "/") + "/"
    assert check_archive(str(root / "gone.rar"), shape).state is ArchiveState.MISSING
    # 路径不在当前根下: 旧位置
    other = tmp_path / "Other"
    other.mkdir()
    assert check_archive(str(other / "gone.rar"), str(root)).state is ArchiveState.RELOCATED
    # 前缀相同但不是子目录, 不算在根下
    assert check_archive(str(tmp_path / "Upload2" / "gone.rar"), str(root)).state is ArchiveState.RELOCATED
    unset = check_archive(str(root / "gone.rar"), "")
    assert (unset.state, unset.cause) == (ArchiveState.UNREACHABLE, UnreachableCause.ROOT_UNSET)
    nodir = check_archive(str(tmp_path / "nope" / "gone.rar"), str(tmp_path / "nope"))
    assert (nodir.state, nodir.cause) == (ArchiveState.UNREACHABLE, UnreachableCause.ROOT_MISSING)


def test_root_probe_checks_each_root_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    probe = RootProbe()
    original = type(tmp_path).is_dir

    def counting(self: Path) -> bool:
        calls.append(str(self))
        return original(self)

    monkeypatch.setattr(type(tmp_path), "is_dir", counting)
    for index in range(5):
        check_archive(str(tmp_path / f"{index}.rar"), str(tmp_path), probe)
    assert calls.count(str(tmp_path)) == 1
