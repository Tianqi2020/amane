"""Q359、Q389: 抓取 / 汇总 / 解析一侧模块的代码规范 (函数内 import, 重复的时区补齐小函数)."""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "amane"
MODULES = (
    "aggregate",
    "crawlers",
    "sources",
    "reviews",
    "parsing",
    "semantic",
    "llm",
    "net",
    "forum",
    "javlibrary_sync",
)


def _trees() -> Iterator[tuple[Path, str, ast.Module]]:
    for module in MODULES:
        for path in sorted((SRC / module).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            yield path, text, ast.parse(text)


def test_q359_function_level_imports_state_why() -> None:
    """AGENTS.md 禁止内部导入: 留下的 (成环、重依赖、平台专用) 每处写明原因."""
    missing: list[str] = []
    for path, text, tree in _trees():
        lines = text.split("\n")
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            missing += [
                f"{path.relative_to(SRC).as_posix()}:{node.lineno}"
                for node in ast.walk(function)
                if isinstance(node, ast.Import | ast.ImportFrom)
                and not re.search(r"noqa: PLC0415\s+#\s*\S", lines[node.lineno - 1])
            ]
    assert sorted(set(missing)) == []


def test_q389_timezone_fill_helper_is_shared() -> None:
    copies = [
        f"{path.relative_to(SRC).as_posix()}:{node.name}"
        for path, _, tree in _trees()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in {"_aware", "_utc", "_as_utc"}
    ]
    assert copies == []
