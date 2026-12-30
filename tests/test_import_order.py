"""(fork) 单独导入一个模块也要成功: 测试收集顺序、脚本与 worker 子进程的导入起点各不相同, 循环导入只在某些起点上报错."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module",
    [
        "amane.api.routes",
        "amane.api.deps",
        "amane.app.bootstrap",
        "amane.handlers",
        "amane.library.rar",
        "amane.aggregate",
        "amane.aggregate.engine",
        "amane.aggregate.special_edition",
        "amane.aggregate.actor_identity",
        "amane.compilation.judge",
        "amane.compilation.service",
        "amane.lineage.recompute",
        "amane.server",
        "amane.undo",
        "amane.undo.capture",
        "amane.undo.discard",
        "amane.undo.finish",
        "amane.undo.legacy",
        "amane.undo.recycle",
        "amane.undo.restore",
        "amane.undo.rows",
        "amane.undo.store",
        "amane.undo.translations",
        "amane.undo.trash_back",
    ],
)
def test_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    done = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", f"import {module}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=False,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
    )

    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")[-2000:]
