"""删目录树不进名称代理目录 (Q552). 只从 ``fsops.rmtree_nofollow`` 进."""

import os
import sys
from pathlib import Path

import pytest

from amane.library import fsops


@pytest.mark.skipif(sys.platform != "win32", reason="名称代理目录只有 Windows 有")
def test_removing_a_tree_leaves_what_a_name_surrogate_points_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q552) 既不是 junction 也不是符号链接的名称代理目录 (WCI 等) 本机造不出来, 打桩: 摘掉入口时内容留在目标处."""
    tree = tmp_path / "tree"
    surrogate = tree / "a" / "surrogate"
    surrogate.mkdir(parents=True)
    (surrogate / "keep.bin").write_bytes(b"x")
    target = tmp_path / "target"
    real_rmdir = Path.rmdir

    def rmdir(path: Path) -> None:
        if path.name == "surrogate":
            path.rename(target)
        else:
            real_rmdir(path)

    def readlink(path: object, **kwargs: object) -> str:
        raise ValueError("not a symbolic link")

    ino = surrogate.lstat().st_ino
    monkeypatch.setattr(fsops, "is_name_surrogate", lambda st: st.st_ino == ino, raising=False)
    monkeypatch.setattr(os, "readlink", readlink)
    monkeypatch.setattr(Path, "rmdir", rmdir)

    fsops.rmtree_nofollow(tree)

    assert not tree.exists()
    assert (target / "keep.bin").exists()
