"""(fork) 导出 / 导入时明文 keys.json 短暂落在系统临时目录: 进程被强杀留下的, 下次启动时清掉."""

from __future__ import annotations

import os
import tempfile
import time
from typing import TYPE_CHECKING

import pytest

from amane.library.discard_export import sweep_leftovers

if TYPE_CHECKING:
    from pathlib import Path


def _dir(root: Path, name: str, *, age: float = 0) -> Path:
    path = root / name
    path.mkdir()
    (path / "keys.json").write_text("FAKE", encoding="utf-8")
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def test_only_dead_export_and_import_folders_are_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    gone = [
        _dir(tmp_path, "amane-export-111-abcdefgh"),
        _dir(tmp_path, "amane-import-111-abcdefgh"),
        _dir(tmp_path, f"amane-export-{os.getpid()}-abcdefgh"),  # 进程号被重用: 刚启动时自己没有在导出
        _dir(tmp_path, "amane-export-noowner", age=7200),
        _dir(tmp_path, "amane-import-222-ancient1", age=7200),  # 进程号后来被别的程序用了
    ]
    kept = [
        _dir(tmp_path, "amane-export-222-abcdefgh"),  # 别的实例正在导出
        _dir(tmp_path, "amane-export-noowner2"),
        _dir(tmp_path, "amane-pack-111-abcdefgh", age=7200),
        _dir(tmp_path, "someone-else-export-111-x", age=7200),
    ]
    plain = tmp_path / "amane-export-111-file"
    plain.write_text("x", encoding="utf-8")

    assert sweep_leftovers(lambda pid: pid == 222) == len(gone)

    assert not any(path.exists() for path in gone)
    assert all((path / "keys.json").is_file() for path in kept) and plain.is_file()
