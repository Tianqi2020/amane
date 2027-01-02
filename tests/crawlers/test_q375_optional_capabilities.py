"""(fork) Q375 (G03a-13①): 爬虫层不再用字面量属性名 ``getattr`` / ``hasattr`` 探测对象的能力."""

from __future__ import annotations

import ast
from pathlib import Path

CRAWLERS = Path(__file__).parents[2] / "src" / "amane" / "crawlers"
#: 审核点名的文件; 异常对象与落库行上的取值不在这一条里.
FILES = ("actor/base.py", "archive.py", "base.py", "host_gate.py", "http.py")


def _literal_probes(path: Path) -> list[str]:
    return [
        f"{path.name}:{node.lineno}"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("getattr", "hasattr")
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
    ]


def test_q375_no_literal_attribute_probes() -> None:
    assert [hit for name in FILES for hit in _literal_probes(CRAWLERS / name)] == []
