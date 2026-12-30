"""G02b-17: fork 代码的函数不应超过门槛 (复杂度 >= 28 或超过 140 行).

按审查列出的函数逐个量: 行数用 ast, 复杂度用 ruff C901. 这是代码规模的事实核对, 「该不该拆」另行判断."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "src" / "amane" / "handlers"
FUNCTIONS = [
    ("scrape.py", "_handle"),
    ("recompute.py", "handle"),
    ("sources_backfill.py", "_r18dev_recheck"),
    ("scrape.py", "_translate_plot"),
]


def _complexities(path: Path) -> dict[int, int]:
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache", "--select", "C901", "--output-format"]
        + ["json", "--config", "lint.mccabe.max-complexity=1", str(path)],
        capture_output=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        check=False,
    )
    if not done.stdout:
        pytest.skip("ruff unavailable")
    return {d["location"]["row"]: int(re.findall(r"\((\d+) >", d["message"])[0]) for d in json.loads(done.stdout)}


@pytest.mark.parametrize(("file", "name"), FUNCTIONS, ids=[f"{f}:{n}" for f, n in FUNCTIONS])
def test_function_stays_within_the_size_limits(file: str, name: str) -> None:
    path = ROOT / file
    if not path.exists():
        found = list(ROOT.parent.rglob(file))
        assert found, file
        path = found[0]
    nodes = [
        n
        for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    ]
    assert nodes, f"{name} not found in {path}"
    node = max(nodes, key=lambda n: (n.end_lineno or 0) - n.lineno)
    lines = (node.end_lineno or 0) - node.lineno + 1
    complexity = _complexities(path).get(node.lineno, 1)
    assert lines <= 140 and complexity < 28, f"{name}: {lines} lines, complexity {complexity}"
