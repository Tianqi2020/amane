"""(fork) Q392: 系列种类规则改了要加 ``RULE_VERSION``, 否则按旧规则问过大模型的判定一直沿用."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from amane.crawlers import series_kinds

#: (规则版本, ``series_kinds.py`` 去掉文档串与注释后的指纹). 改了这个文件: 判定结果会变就把 ``RULE_VERSION`` 加 1, 两个值一起更新;
#: 只是整理代码, 只更新指纹.
PINNED = (6, "dd3806a215e2a51d")


def _fingerprint() -> str:
    tree = ast.parse(Path(series_kinds.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef):
            node.body = [
                s for s in node.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
            ] or [ast.Pass()]
    return hashlib.sha256(ast.unparse(tree).encode()).hexdigest()[:16]


def test_rule_changes_bump_the_rule_version() -> None:
    assert (series_kinds.RULE_VERSION, _fingerprint()) == PINNED
