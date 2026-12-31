"""(fork) skills/amane-parley 要在 Python 3.8 及以上导入 (SKILL.md)."""

import ast
from pathlib import Path


def test_parley_parses_with_the_oldest_supported_grammar() -> None:
    source = (Path(__file__).parents[2] / "skills" / "amane-parley" / "parley.py").read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 8))
