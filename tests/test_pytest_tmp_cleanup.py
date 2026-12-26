"""通过的测试不留临时文件夹, 失败的留着; 测试里换掉 ``os`` 的函数不影响收尾."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_SAMPLE = """
import os

def test_ok(tmp_path):
    (tmp_path / "a.txt").write_text("a")

def test_patched(monkeypatch, tmp_path):
    (tmp_path / "sub").mkdir()
    monkeypatch.setattr(os, "rmdir", lambda path: 1 / 0)
    monkeypatch.setattr(os, "lstat", lambda path: 1 / 0)

def test_bad(tmp_path):
    (tmp_path / "b.txt").write_text("b")
    assert False
"""


def test_only_failed_tests_keep_their_folder(tmp_path: Path) -> None:
    (tmp_path / "test_sample.py").write_text(_SAMPLE, encoding="utf-8")
    base = tmp_path / "base"
    result = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-p", "tests.pytest_tmp_cleanup", "-p", "no:cacheprovider"),
            *(f"--basetemp={base}", f"--rootdir={tmp_path}", str(tmp_path / "test_sample.py")),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert "1 failed, 2 passed" in result.stdout, result.stdout + result.stderr
    assert "error" not in result.stdout.splitlines()[-1]
    left = sorted(path.name for path in base.iterdir() if path.is_dir() and not path.is_symlink())
    assert left == ["test_bad0"]
