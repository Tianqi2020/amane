#!/usr/bin/env python3
"""(fork) CI 检查: 改了影片 / 分类 / 演员规则文件的 PR 要登记规则变更, 或在正文写明不影响已有数据.

影片规则文件与登记表都在 ``src/amane/lineage/rule_changes_movie.py`` (``MOVIE_RULE_PATHS`` / ``MOVIE_RULE_EXCLUDES`` / ``MOVIE_RULES``).
改了规则文件时, 登记表里要有新增的登记才算登记 (影片 / 分类: 要有新编号, 改旧编号的生效时刻或给它加站不算;
演员: ``rule_changes.py`` 里新增了 ``subject="actor"`` 的登记). 只改了登记表文件里的别的内容不算.
另外提醒 (只警告, 不让 CI 失败): 改了某个站的解析, 而它的旧快照既不能用存着的原文重新解析 (``sources/reparse.py``), 这次又没登记
补取 (``MOVIE_RULES_REFETCH``), 库里按旧解析取到的值会一直留着. 确实不影响已有值的写 ``rule-change(site): none <理由>``.

不改变已有取值的 PR 在正文按类别各写一行: ``rule-change(movie): none <理由>``, ``rule-change(facet): ...``, ``rule-change(actor): ...``;
不带类别的 ``rule-change: none <理由>`` 仍然有效, 对三类都算.

用法: ``python scripts/check_rule_registration.py <base>`` (比 ``<base>...HEAD``; PR 正文取环境变量 ``PR_BODY``).
只用标准库: 登记数据文件用 ``runpy`` 执行取值, 不导入 amane 包, CI 不必装依赖.
"""

from __future__ import annotations

import ast
import os
import re
import runpy
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REGISTRY = "src/amane/lineage/rule_changes_movie.py"
FACET_REGISTRY = "src/amane/lineage/rule_changes_facet.py"
"""(12-21 审计 P2) 分类规则的登记表: 改了它的 ``FACET_RULE_PATHS`` 里的文件要在这里登记 (或同样在正文写豁免行)."""
ACTOR_PATHS = "src/amane/lineage/rule_changes_actor.py"
ACTOR_REGISTRY = "src/amane/lineage/rule_changes.py"
"""演员规则登记写在这里; 这个文件也放别的代码, 所以只认新增了 ``subject="actor"`` 行的改动."""
KINDS = {REGISTRY: ("影片", "movie", "MOVIE_RULES"), FACET_REGISTRY: ("分类", "facet", "FACET_RULES")}
KINDS[ACTOR_REGISTRY] = ("演员", "actor", "RULE_CHANGES")
REPARSE = "src/amane/sources/reparse.py"
SITE_DIR = "src/amane/crawlers/sites/"
SITE_FILES = {"stashbox": "javstash"}
"""文件名与站键不同的来源."""
WAIVER = re.compile(
    r"^[ \t]*rule-change(?:\((?P<kind>movie|facet|actor|site)\))?:[ \t]*none\b[ \t:：,，—-]*(?P<why>\S.*)$",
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


def table_entries(source: str) -> set[str]:
    """影片 / 分类登记表里登记的编号; 只认 ``MOVIE_RULES`` / ``FACET_RULES`` 的行: 补取 / 重新解析表里没有对应行的编号,
    运行时会被忽略. 源码为空时没有."""
    namespace: dict[str, Any] = {}
    exec(compile(source, "registry", "exec"), namespace)  # 登记表只放纯数据
    found: set[str] = set()
    for name in ("MOVIE_RULES", "FACET_RULES"):
        found |= {row[0] for row in namespace.get(name, ())}
    return found


def registers_table_rule(before: str, after: str) -> bool:
    """影片 / 分类登记表这次有没有新编号 (``before`` / ``after``: 改动前后登记表的源码). 只有新编号会触发自动重跑:
    改旧编号的生效时刻、给旧编号加站都不算."""
    return bool(table_entries(after) - table_entries(before))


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


def load_reparsable(root: Path) -> set[str]:
    """``sources/reparse.py`` 的 ``_ENTRIES`` 里能重新解析的站 (按语法树取, 不导入包)."""
    for node in ast.parse((root / REPARSE).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_ENTRIES":
            return {
                key.value
                for table in ast.walk(node)
                if isinstance(table, ast.Dict)
                for key in table.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
    raise ValueError(f"{REPARSE} 里找不到 _ENTRIES")


def added_refetch(base: str, head: str) -> set[str]:
    """登记表这次新增了补取登记的站 (``base`` / ``head``: 改动前后登记表的源码; 原来没有这个文件时给空串)."""

    def table(source: str) -> dict[str, tuple[str, ...]]:
        namespace: dict[str, Any] = {}
        exec(compile(source, REGISTRY, "exec"), namespace)  # 登记表只放纯数据
        found: dict[str, tuple[str, ...]] = namespace.get("MOVIE_RULES_REFETCH", {})
        return found

    old = table(base)
    return {site for rule, sites in table(head).items() if rule not in old for site in sites}


def unreachable_sites(
    changed: Sequence[str], body: str, *, reparsable: set[str], refetched: set[str], added: Sequence[str] = ()
) -> list[str]:
    """解析改了、旧快照却改不到的站. ``added``: 这次新增的文件, 新加的站没有按旧解析取到的值."""
    if any((w.group("kind") or "site").lower() in ("site", "movie") for w in WAIVER.finditer(body)):
        return []
    stems = (
        f.removeprefix(SITE_DIR).removesuffix(".py")
        for f in changed
        if f.startswith(SITE_DIR) and f.endswith(".py") and f not in added
    )
    sites = {SITE_FILES.get(s, s) for s in stems if "/" not in s and not s.startswith("_")}
    return sorted(sites - reparsable - refetched)


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        print("用法: check_rule_registration.py <base>", file=sys.stderr)  # noqa: T201
        return 2
    root = Path(__file__).resolve().parent.parent
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{argv[1]}...HEAD"], capture_output=True, text=True, check=True, cwd=root
    )
    changed, body = diff.stdout.split(), os.environ.get("PR_BODY", "")
    added = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "--diff-filter=A", f"{argv[1]}...HEAD"],
        capture_output=True,
        text=True,
        check=True,
        cwd=root,
    ).stdout.split()
    registry_diff = subprocess.run(
        ["git", "diff", f"{argv[1]}...HEAD", "--", ACTOR_REGISTRY],
        capture_output=True,
        encoding="utf-8",
        check=True,
        cwd=root,
    )
    registered = registers_actor_rule(registry_diff.stdout)
    actor_changed = changed if registered else [f for f in changed if f != ACTOR_REGISTRY]

    forked = subprocess.run(
        ["git", "merge-base", argv[1], "HEAD"], capture_output=True, text=True, check=True, cwd=root
    ).stdout.strip()  # 与上面的三点比较同一个基点: 基线分支之后自己加的登记不算数

    def source_at_base(path: str) -> str:
        shown = subprocess.run(
            ["git", "show", f"{forked}:{path}"], capture_output=True, encoding="utf-8", check=False, cwd=root
        )
        return shown.stdout if shown.returncode == 0 else ""

    def counted(registry: str) -> list[str]:
        """登记表文件只在有新增登记时留在改动列表里."""
        new = (root / registry).read_text(encoding="utf-8")
        if registers_table_rule(source_at_base(registry), new):
            return changed
        return [f for f in changed if f != registry]

    results = [
        check(counted(REGISTRY), body, *load_paths(root)),
        check(counted(FACET_REGISTRY), body, *load_facet_paths(root), registry=FACET_REGISTRY),
        check(actor_changed, body, *load_actor_paths(root), registry=ACTOR_REGISTRY),
    ]
    for ok, message in results:
        print(message if ok else f"::error::{message}")  # noqa: T201
    refetched = added_refetch(source_at_base(REGISTRY), (root / REGISTRY).read_text(encoding="utf-8"))
    if stale := unreachable_sites(changed, body, reparsable=load_reparsable(root), refetched=refetched, added=added):
        print(  # noqa: T201
            f"::warning::这些站的解析文件改了, 旧快照既不能重新解析、这次也没登记补取: {', '.join(stale)}. "
            "改到了取值的在 MOVIE_RULES_REFETCH 登记补取; 不影响已有值的在 PR 正文写 `rule-change(site): none <理由>`."
        )
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
