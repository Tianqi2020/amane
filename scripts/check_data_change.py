#!/usr/bin/env python3
"""(fork) CI 检查: 会改动库里已有内容的 PR, 正文要写明条数和改动清单的哈希.

会改动已有内容指: 规则登记表新增了登记 (影片 / 分类 / 演员, 含补取与重新解析), 或新增的数据库迁移里有改数据的语句.
这样的 PR 在正文写一行 ``data-change: <条数> <清单文件的 SHA-256>``. 改了规则文件但没有登记的 (``rule-change: none``)
另写一行 ``data-change: none <理由>``. 清单含片名与番号, 不进仓库也不进正文, 正文只写条数和哈希.

用法: ``python scripts/check_data_change.py [--json] <base> [<head>]`` (比 ``<base>...<head>``, head 缺省 HEAD;
正文取环境变量 ``PR_BODY``). ``--json`` 只打印一行结果.

只用标准库, 不导入 amane 包. 判规则文件的函数取自 ``check_rule_registration.py``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import types
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REGISTRATION_SCRIPT = "scripts/check_rule_registration.py"
MIGRATIONS = "src/amane/db/migrations/versions/"
LINE = re.compile(
    r"^[ \t]*data-change:[ \t]*(?:(?P<count>\d+)[ \t]+(?P<sha>[0-9a-f]{64})[ \t\r]*$"
    r"|none\b[ \t:：,，—-]*(?P<why>\S.*)$)",
    re.IGNORECASE | re.MULTILINE,
)
SQL = re.compile(r"^\s*(UPDATE|DELETE|INSERT|REPLACE)\b", re.IGNORECASE)
FILL = re.compile(
    r"^\s*UPDATE\s+(?P<table>\w+)\s+SET\s+(?P<sets>.+?)(?:\s+WHERE\s.*)?;?\s*$", re.IGNORECASE | re.DOTALL
)
ASSIGN = re.compile(r"^\s*(\w+)\s*=\s*(?:'[^']*'|-?\d+(?:\.\d+)?|NULL|TRUE|FALSE)\s*$", re.IGNORECASE)
WRITERS = ("insert", "update", "delete")


@dataclass
class Result:
    needs: bool
    why: list[str]
    ok: bool
    message: str
    count: int | None
    sha: str | None


def git(root: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", *args], capture_output=True, encoding="utf-8", errors="replace", check=check, cwd=root
    )
    return done.stdout if done.returncode == 0 else ""


def load_registration(root: Path, head: str) -> Any:
    """取 ``head`` 里的 ``check_rule_registration.py``: 本脚本可能被复制到仓库外运行, 不能按包导入."""
    module = types.ModuleType("check_rule_registration")
    source = git(root, "show", f"{head}:{REGISTRATION_SCRIPT}")
    exec(compile(source, REGISTRATION_SCRIPT, "exec"), module.__dict__)
    return module


def table(source: str, path: str) -> dict[str, Any]:
    """登记表只放纯数据, 直接执行取值; 文件不存在时为空."""
    namespace: dict[str, Any] = {}
    exec(compile(source, path, "exec"), namespace)
    return namespace


def new_registrations(registration: Any, old: dict[str, str], new: dict[str, str], actor_diff: str) -> list[str]:
    """``old`` / ``new``: 登记表路径到改动前后的源码."""
    why: list[str] = []
    for path, name in ((registration.REGISTRY, "MOVIE_RULES"), (registration.FACET_REGISTRY, "FACET_RULES")):
        before, after = table(old[path], path), table(new[path], path)
        ids = {row[0] for row in before.get(name, ())}
        why += [f"{name} 新增登记 {row[0]}" for row in after.get(name, ()) if row[0] not in ids]
    before = table(old[registration.REGISTRY], registration.REGISTRY)
    after = table(new[registration.REGISTRY], registration.REGISTRY)
    for name in ("MOVIE_RULES_REFETCH", "MOVIE_RULES_REPARSE"):
        was = {(rule, site) for rule, sites in before.get(name, {}).items() for site in sites}
        now = {(rule, site) for rule, sites in after.get(name, {}).items() for site in sites}
        why += [f"{name} 新增 {rule}: {site}" for rule, site in sorted(now - was)]
    added = re.findall(r'^\+(?!\+).*subject="(actor|movie|facet)"', actor_diff, re.MULTILINE)
    why += [f"{registration.ACTOR_REGISTRY} 新增 {subject} 规则登记" for subject in added]
    return why


def _strings(tree: ast.Module) -> list[str]:
    """代码里的字符串常量, 不含文档字符串."""
    docs = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs
    ]


def _added_columns(tree: ast.Module) -> set[str]:
    """本次迁移里 ``add_column`` 加的列名."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_column":
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "Column"
                ):
                    first = inner.args[0] if inner.args else None
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        names.add(first.value)
    return names


def _fills_new_columns(sql: str, added: set[str]) -> bool:
    """只给本次新加的列填固定默认值的 UPDATE."""
    match = FILL.match(sql)
    if match is None:
        return False
    assigns = [ASSIGN.match(part) for part in match["sets"].split(",")]
    return all(a is not None and a[1] in added for a in assigns)


def changes_data(source: str) -> bool:
    """迁移源码里有没有改数据的语句; 只加列加表不算."""
    tree = ast.parse(source)
    added = _added_columns(tree)
    if any(SQL.match(s) and not _fills_new_columns(s, added) for s in _strings(tree)):
        return True
    imported = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy")
        for alias in node.names
        if alias.name in WRITERS
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in imported:
            return True
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr == "bulk_insert":
            return True
        # ``sa.update(t)`` 与 ``t.update()``; 带参数的 ``dict.update(...)`` / ``list.insert(...)`` 不算
        library = isinstance(func.value, ast.Name) and func.value.id in ("sa", "sqlalchemy")
        if func.attr in WRITERS and (library or not node.args):
            return True
    return False


def judge(why: Sequence[str], unregistered: Sequence[str], body: str) -> Result:
    """``why``: 会改动已有内容的依据; ``unregistered``: 改了规则文件的类别 (没有新增登记时要写明理由)."""
    lines = list(LINE.finditer(body))
    listed = next((m for m in lines if m["sha"]), None)
    count = int(listed["count"]) if listed else None
    sha = listed["sha"].lower() if listed else None
    needs = bool(why)
    if needs:
        ok = listed is not None
        message = (
            f"会改动已有内容, 正文写明了 {count} 条与清单哈希"
            if ok
            else "会改动已有内容 (" + "; ".join(why) + "), PR 正文要有一行 `data-change: <条数> <清单文件 SHA-256>`"
        )
    elif unregistered:
        ok = bool(lines)
        message = (
            "改了规则文件, 正文写明了对已有内容的影响"
            if ok
            else f"改了{'、'.join(unregistered)}规则文件但没有新增登记, PR 正文要有一行 `data-change: none <理由>`"
        )
    else:
        ok, message = True, "不改已有内容"
    return Result(needs, list(why), ok, message, count, sha)


def inspect(root: Path, base: str, head: str, body: str) -> Result:
    registration = load_registration(root, head)
    merge_base = git(root, "merge-base", base, head).strip()
    status = git(root, "diff", "--name-status", "--no-renames", merge_base, head)
    changes = [line.split("\t", 1) for line in status.splitlines() if "\t" in line]
    changed = [path for _, path in changes]
    paths = (registration.REGISTRY, registration.FACET_REGISTRY)
    old = {p: git(root, "show", f"{merge_base}:{p}", check=False) for p in paths}
    new = {p: git(root, "show", f"{head}:{p}", check=False) for p in paths}
    actor_diff = git(root, "diff", merge_base, head, "--", registration.ACTOR_REGISTRY)
    why = new_registrations(registration, old, new, actor_diff)
    why += [
        f"迁移 {path.removeprefix(MIGRATIONS)} 有改数据的语句"
        for state, path in changes
        if state == "A"
        and path.startswith(MIGRATIONS)
        and path.endswith(".py")
        and changes_data(git(root, "show", f"{head}:{path}"))
    ]
    unregistered = [
        label
        for label, (prefixes, excludes) in (
            ("影片", registration.load_paths(root)),
            ("分类", registration.load_facet_paths(root)),
            ("演员", registration.load_actor_paths(root)),
        )
        # 演员登记表 (``rule_changes.py``) 同时放别的代码, 它自身的改动不算规则文件改动
        if registration.rule_files([f for f in changed if f != registration.ACTOR_REGISTRY], prefixes, excludes)
    ]
    return judge(why, unregistered, body)


def main(argv: Sequence[str]) -> int:
    args = list(argv[1:])
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if len(args) not in (1, 2):
        print("用法: check_data_change.py [--json] <base> [<head>]", file=sys.stderr)  # noqa: T201
        return 2
    head = args[1] if len(args) == 2 else "HEAD"
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    result = inspect(root, args[0], head, os.environ.get("PR_BODY", ""))
    if as_json:
        print(json.dumps(asdict(result), ensure_ascii=False))  # noqa: T201
    else:
        print(result.message if result.ok else f"::error::{result.message}")  # noqa: T201
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
