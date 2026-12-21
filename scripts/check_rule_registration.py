#!/usr/bin/env python3
"""(fork) CI 检查: 改了影片规则文件的 PR 要登记规则变更, 或在正文写明不影响已有数据.

影片规则文件与登记表都在 ``src/amane/lineage/rule_changes_movie.py`` (``MOVIE_RULE_PATHS`` / ``MOVIE_RULE_EXCLUDES`` / ``MOVIE_RULES``).
改了规则文件时, 登记表文件也在改动里才算登记; 不改变已有影片取值的 PR 在正文写一行 ``rule-change: none <理由>``.

用法: ``python scripts/check_rule_registration.py <base>`` (比 ``<base>...HEAD``; PR 正文取环境变量 ``PR_BODY``).
只用标准库: 登记数据文件用 ``runpy`` 执行取值, 不导入 amane 包, CI 不必装依赖.
"""

from __future__ import annotations

import os
import re
import runpy
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REGISTRY = "src/amane/lineage/rule_changes_movie.py"
WAIVER = re.compile(r"^[ \t]*rule-change:[ \t]*none\b[ \t:：,，—-]*(\S.*)$", re.IGNORECASE | re.MULTILINE)
"""豁免行: ``rule-change: none`` 后面必须跟理由."""


def load_paths(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    data = runpy.run_path(str(root / REGISTRY))
    return tuple(data["MOVIE_RULE_PATHS"]), tuple(data["MOVIE_RULE_EXCLUDES"])


def rule_files(changed: Sequence[str], prefixes: Sequence[str], excludes: Sequence[str]) -> list[str]:
    """改动里属于影片规则的文件: 前缀命中且没被排除."""
    patterns = [re.compile(p) for p in excludes]
    return sorted(f for f in changed if f.startswith(tuple(prefixes)) and not any(p.search(f) for p in patterns))


def check(changed: Sequence[str], body: str, prefixes: Sequence[str], excludes: Sequence[str]) -> tuple[bool, str]:
    """返回 (是否通过, 说明)."""
    hits = rule_files(changed, prefixes, excludes)
    if not hits:
        return True, "没有改影片规则文件"
    if REGISTRY in changed:
        return True, f"改了 {len(hits)} 个影片规则文件, 已登记"
    if (waiver := WAIVER.search(body)) is not None:
        return True, f"改了 {len(hits)} 个影片规则文件, 正文声明不影响已有数据: {waiver.group(1).strip()}"
    listed = "\n".join(f"  {f}" for f in hits)
    return False, (
        f"改了影片规则文件却没有登记规则变更:\n{listed}\n"
        f"在 {REGISTRY} 的 MOVIE_RULES 末尾加一行 (开发版启动后会自动重算并采用); "
        "确实不改变已有影片取值的, 在 PR 正文写一行 `rule-change: none <理由>`."
    )


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        print("用法: check_rule_registration.py <base>", file=sys.stderr)  # noqa: T201
        return 2
    root = Path(__file__).resolve().parent.parent
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{argv[1]}...HEAD"], capture_output=True, text=True, check=True, cwd=root
    )
    ok, message = check(diff.stdout.split(), os.environ.get("PR_BODY", ""), *load_paths(root))
    print(message if ok else f"::error::{message}")  # noqa: T201
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
