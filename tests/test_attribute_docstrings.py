"""(fork, Q365 / Q419) 模块与类里的说明字符串要紧跟它说明的那个赋值: 放错位置的读起来是在说前一个定义, 也进不了接口文档."""

from __future__ import annotations

import ast
from pathlib import Path

import amane

_DEFINES = (ast.Assign, ast.AnnAssign, ast.TypeAlias)


def test_q365_q419_no_dangling_docstrings() -> None:
    root = Path(amane.__file__).parent
    dangling: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Module | ast.ClassDef):
                continue
            for before, statement in zip(node.body, node.body[1:], strict=False):
                value = statement.value if isinstance(statement, ast.Expr) else None
                text = isinstance(value, ast.Constant) and isinstance(value.value, str)
                if text and not isinstance(before, _DEFINES):
                    dangling.append(f"{path.relative_to(root).as_posix()}:{statement.lineno}")
    assert dangling == []
