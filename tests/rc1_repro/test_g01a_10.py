"""G01a-10: 上游文件里的 fork 改动附近应有 (fork) 标注 (docs/dev/upstream-sync.md「fork 内改动的写法」).

口径 (放宽): 相对 ``upstream/main`` 的共同祖先, 每个新增行块 (不含只有 import / 空行 / 注释的) 在前后 10 行内, 或它所在的任一层
类 / 函数开头 6 行与文档串里, 有 ``(fork``. 没有 upstream 远端的环境跳过."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
FILES = [
    f"src/amane/db/{name}"
    for name in (
        "models.py",
        "repo_types.py",
        "__init__.py",
        "actor_lookup.py",
        "repository.py",
        "profiling.py",
        "engine.py",
        "migrations/env.py",
        "actor_person.py",
        "sqlite_migrate.py",
        "embeddings.py",
    )
]
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _git(*args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, encoding="utf-8", creationflags=_NO_WINDOW, check=False
    )
    if done.returncode:
        pytest.skip(f"git {args[0]} unavailable")
    return done.stdout


def _trivial(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith(("import ", "from ", "#", ")", "]")) or bool(re.fullmatch(r'"?\w+"?,?', s))


def test_fork_changes_in_upstream_files_are_marked() -> None:
    base = _git("merge-base", "HEAD", "upstream/main").strip()
    unmarked: list[str] = []
    for path in FILES:
        if subprocess.run(
            ["git", "cat-file", "-e", f"{base}:{path}"],
            cwd=ROOT,
            capture_output=True,
            creationflags=_NO_WINDOW,
            check=False,
        ).returncode:
            continue  # 整个文件是 fork 的
        source = (ROOT / path).read_text(encoding="utf-8")
        lines = source.splitlines()
        defs = [
            n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        ]
        for match in _HUNK.finditer(_git("diff", "-U0", base, "HEAD", "--", path)):
            first, count = int(match[1]), int(match[2] or 1)
            if not count or all(_trivial(x) for x in lines[first - 1 : first - 1 + count]):
                continue
            near = lines[max(0, first - 11) : first - 1 + count + 10]
            for node in defs:
                if node.lineno <= first <= (node.end_lineno or node.lineno):
                    top = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                    near += lines[max(0, top - 3) : node.lineno + 6]
                    near += (ast.get_docstring(node) or "").splitlines()
            if not any("(fork" in x for x in near):
                unmarked.append(f"{path.removeprefix('src/amane/db/')}:{first}")
    assert not unmarked, f"{len(unmarked)} hunks without a (fork) mark: {' '.join(unmarked)}"
