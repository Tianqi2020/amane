#!/usr/bin/env python3
"""(fork) CI 检查: 改了影片 / 分类 / 演员规则文件的 PR 要登记规则变更, 或在正文写明不影响已有数据.

影片规则文件与登记表都在 ``src/amane/lineage/rule_changes_movie.py`` (``MOVIE_RULE_PATHS`` / ``MOVIE_RULE_EXCLUDES`` / ``MOVIE_RULES``).
改了规则文件时, 登记表文件也在改动里才算登记 (演员: ``rule_changes.py`` 里新增了 ``subject="actor"`` 的登记).
不改变已有取值的 PR 在正文按类别各写一行: ``rule-change(movie): none <理由>``, ``rule-change(facet): ...``, ``rule-change(actor): ...``;
不带类别的 ``rule-change: none <理由>`` 仍然有效, 对三类都算.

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
FACET_REGISTRY = "src/amane/lineage/rule_changes_facet.py"
"""(12-21 审计 P2) 分类规则的登记表: 改了它的 ``FACET_RULE_PATHS`` 里的文件要在这里登记 (或同样在正文写豁免行)."""
ACTOR_PATHS = "src/amane/lineage/rule_changes_actor.py"
ACTOR_REGISTRY = "src/amane/lineage/rule_changes.py"
"""演员规则登记写在这里; 这个文件也放别的代码, 所以只认新增了 ``subject="actor"`` 行的改动."""
KINDS = {REGISTRY: ("影片", "movie", "MOVIE_RULES"), FACET_REGISTRY: ("分类", "facet", "FACET_RULES")}
KINDS[ACTOR_REGISTRY] = ("演员", "actor", "RULE_CHANGES")
WAIVER = re.compile(
    r"^[ \t]*rule-change(?:\((?P<kind>movie|facet|actor)\))?:[ \t]*none\b[ \t:：,，—-]*(?P<why>\S.*)$",
    re.IGNORECASE | re.MULTILINE,
)
"""豁免行: ``rule-change: none`` / ``rule-change(类别): none`` 后面必须跟理由."""


def load_paths(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    data = runpy.run_path(str(root / REGISTRY))
    return tuple(data["MOVIE_RULE_PATHS"]), tuple(data["MOVIE_RULE_EXCLUDES"])


def load_facet_paths(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    data = runpy.run_path(str(root / FACET_REGISTRY))
    return tuple(data["FACET_RULE_PATHS"]), tuple(data["FACET_RULE_EXCLUDES"])


def load_actor_paths(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    data = runpy.run_path(str(root / ACTOR_PATHS))
    return tuple(data["ACTOR_RULE_PATHS"]), tuple(data["ACTOR_RULE_EXCLUDES"])


def registers_actor_rule(diff: str) -> bool:
    """登记表文件的改动里有没有新增演员规则."""
    return any(line.startswith("+") and 'subject="actor"' in line for line in diff.splitlines())


def rule_files(changed: Sequence[str], prefixes: Sequence[str], excludes: Sequence[str]) -> list[str]:
    """改动里属于影片规则的文件: 前缀命中且没被排除."""
    patterns = [re.compile(p) for p in excludes]
    return sorted(f for f in changed if f.startswith(tuple(prefixes)) and not any(p.search(f) for p in patterns))


def check(
    changed: Sequence[str], body: str, prefixes: Sequence[str], excludes: Sequence[str], registry: str = REGISTRY
) -> tuple[bool, str]:
    """返回 (是否通过, 说明). ``registry``: 这组规则文件对应的登记表文件 (影片 / 分类 / 演员)."""
    label, kind, table = KINDS[registry]
    hits = rule_files(changed, prefixes, excludes)
    if not hits:
        return True, f"没有改{label}规则文件"
    if registry in changed:
        return True, f"改了 {len(hits)} 个{label}规则文件, 已登记"
    for waiver in WAIVER.finditer(body):
        if (waiver.group("kind") or kind).lower() == kind:
            why = waiver.group("why").strip()
            return True, f"改了 {len(hits)} 个{label}规则文件, 正文声明不影响已有数据: {why}"
    listed = "\n".join(f"  {f}" for f in hits)
    return False, (
        f"改了{label}规则文件却没有登记规则变更:\n{listed}\n"
        f"在 {registry} 的 {table} 末尾加一行 (开发版启动后会自动重算并采用); "
        f"确实不改变已有取值的, 在 PR 正文写一行 `rule-change({kind}): none <理由>`."
    )


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        print("用法: check_rule_registration.py <base>", file=sys.stderr)  # noqa: T201
        return 2
    root = Path(__file__).resolve().parent.parent
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{argv[1]}...HEAD"], capture_output=True, text=True, check=True, cwd=root
    )
    changed, body = diff.stdout.split(), os.environ.get("PR_BODY", "")
    registry_diff = subprocess.run(
        ["git", "diff", f"{argv[1]}...HEAD", "--", ACTOR_REGISTRY],
        capture_output=True,
        encoding="utf-8",
        check=True,
        cwd=root,
    )
    registered = registers_actor_rule(registry_diff.stdout)
    actor_changed = changed if registered else [f for f in changed if f != ACTOR_REGISTRY]
    results = [
        check(changed, body, *load_paths(root)),
        check(changed, body, *load_facet_paths(root), registry=FACET_REGISTRY),
        check(actor_changed, body, *load_actor_paths(root), registry=ACTOR_REGISTRY),
    ]
    for ok, message in results:
        print(message if ok else f"::error::{message}")  # noqa: T201
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
