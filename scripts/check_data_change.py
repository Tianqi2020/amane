#!/usr/bin/env python3
"""(fork) CI 检查: 会改动库里已有内容的 PR, 正文要写明条数和改动清单的哈希.

会改动已有内容指: 规则登记表新增或修改了登记 (影片 / 分类 / 演员, 含补取与重新解析), 或新增、改过代码的数据库迁移在 ``upgrade`` 里改已有数据、删表删列.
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
SQL = re.compile(r"^\s*(UPDATE|DELETE|INSERT|REPLACE|DROP\s+TABLE|ALTER\s+TABLE\s+\S+\s+DROP)\b", re.IGNORECASE)
CTE = re.compile(
    r"^\s*WITH\b.*?\b(UPDATE\s+(OR\s+\w+\s+)?\S+\s+SET|DELETE\s+FROM|INSERT\s+(OR\s+\w+\s+)?INTO|REPLACE\s+INTO)\b",
    re.IGNORECASE | re.DOTALL,
)
TARGET = re.compile(
    r"\b(?:UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM|INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO"
    r"|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|ALTER\s+TABLE)\s+[\"`\[]?(\w+)",
    re.IGNORECASE,
)
"""SQL 写到哪张表."""
CREATE = re.compile(r"^\s*CREATE\s+(?:TEMP\w*\s+)?TABLE\s+(?!IF\b)[\"`\[]?(\w+)", re.IGNORECASE)
COMMENTS = re.compile(r"\A(?:\s*--[^\n]*(?:\n|\Z)|\s*/\*.*?\*/)+", re.DOTALL)
FILL = re.compile(
    r"^\s*UPDATE\s+[\"`]?(?P<table>\w+)[\"`]?\s+SET\s+(?P<sets>.+?)(?:\s+WHERE\s.*)?;?\s*$",
    re.IGNORECASE | re.DOTALL,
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


def actor_rules(source: str) -> dict[str, str]:
    """``rule_changes.py`` 里逐条写出的登记: 编号 → 语法树 (排版与注释不算改动)."""
    found: dict[str, str] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "RuleChange":
            for keyword in node.keywords:
                if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                    found[str(keyword.value.value)] = ast.dump(node)
    return found


def new_registrations(
    registration: Any, old: dict[str, str], new: dict[str, str], actor_diff: str, actor: tuple[str, str] = ("", "")
) -> list[str]:
    """``old`` / ``new``: 登记表路径到改动前后的源码; ``actor``: 演员登记表改动前后的源码."""
    why: list[str] = []
    for path, name in ((registration.REGISTRY, "MOVIE_RULES"), (registration.FACET_REGISTRY, "FACET_RULES")):
        before, after = table(old[path], path), table(new[path], path)
        rows = {row[0]: row for row in before.get(name, ())}
        why += [f"{name} 新增登记 {row[0]}" for row in after.get(name, ()) if row[0] not in rows]
        why += [f"{name} 修改登记 {row[0]}" for row in after.get(name, ()) if row[0] in rows and rows[row[0]] != row]
    before = table(old[registration.REGISTRY], registration.REGISTRY)
    after = table(new[registration.REGISTRY], registration.REGISTRY)
    for name in ("MOVIE_RULES_REFETCH", "MOVIE_RULES_REPARSE"):
        was = {(rule, site) for rule, sites in before.get(name, {}).items() for site in sites}
        now = {(rule, site) for rule, sites in after.get(name, {}).items() for site in sites}
        why += [f"{name} 新增 {rule}: {site}" for rule, site in sorted(now - was)]
    added = re.findall(r'^\+(?!\+).*subject="(actor|movie|facet)"', actor_diff, re.MULTILINE)
    why += [f"{registration.ACTOR_REGISTRY} 新增 {subject} 规则登记" for subject in added]
    was_actor, now_actor = actor_rules(actor[0]), actor_rules(actor[1])
    why += [
        f"{registration.ACTOR_REGISTRY} 修改登记 {key}"
        for key, value in now_actor.items()
        if key in was_actor and was_actor[key] != value
    ]
    return why


_CHAIN_NAMES = frozenset({"revision", "down_revision", "branch_labels", "depends_on"})


def _upgrade_body(tree: ast.Module) -> ast.Module:
    """去掉只有 ``downgrade`` 用到的顶层函数与常量."""
    named: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            named[node.name] = node
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            named.update({t.id: node for t in targets if isinstance(t, ast.Name)})

    def reach(start: str) -> set[str]:
        seen: set[str] = set()
        todo = [start]
        while todo:
            name = todo.pop()
            if name not in seen and name in named:
                seen.add(name)
                todo += [n.id for n in ast.walk(named[name]) if isinstance(n, ast.Name)]
        return seen

    skip = {named[name] for name in reach("downgrade") - reach("upgrade")}
    return ast.Module(body=[node for node in tree.body if node not in skip], type_ignores=[])


def _strings(tree: ast.Module) -> list[tuple[int, str]]:
    """代码里的字符串 (行号, 内容), 不含文档字符串; f-string 的插值处写作 ``{}``. 开头的 SQL 注释去掉."""
    skip = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):  # 先访问 f-string 本身, 再访问它的各段
        if isinstance(node, ast.JoinedStr):
            skip |= {id(part) for part in node.values}
            text = "".join(str(p.value) if isinstance(p, ast.Constant) else "{}" for p in node.values)
            found.append((node.lineno, text))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            found.append((node.lineno, node.value))
    return [(line, COMMENTS.sub("", text)) for line, text in found]


def _method(node: ast.AST) -> str | None:
    """``x.name(...)`` / ``name(...)`` 的 ``name``."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None


class _Tables:
    """迁移里的表名: 字符串常量、常量名, 以及绑定到 ``create_table`` / ``sa.table`` 的变量."""

    def __init__(self, tree: ast.Module) -> None:
        self.names: dict[str, str] = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and (value := self.of(node.value)) is not None
            ):
                self.names[node.targets[0].id] = value

    def of(self, node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Call) and _method(node) in ("create_table", "table", "Table") and node.args:
            return self.of(node.args[0])
        return None


def _column_calls(tree: ast.Module, tables: _Tables) -> dict[ast.Call, str | None]:
    """``add_column`` / ``drop_column`` 调用到它改的表 (认不出时为 None), 含 ``batch_alter_table`` 块里的."""
    found: dict[ast.Call, str | None] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _method(node) in ("add_column", "drop_column"):
            found.setdefault(node, tables.of(node.args[0]) if len(node.args) > 1 else None)
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            call, var = item.context_expr, item.optional_vars
            if not (isinstance(call, ast.Call) and _method(call) == "batch_alter_table" and isinstance(var, ast.Name)):
                continue
            table_name = tables.of(call.args[0]) if call.args else None
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and isinstance(inner.func.value, ast.Name)
                    and inner.func.value.id == var.id
                    and inner.func.attr in ("add_column", "drop_column")
                ):
                    found[inner] = table_name
    return found


def _new_tables(tree: ast.Module, tables: _Tables) -> set[str]:
    """本次迁移新建的表. 先删掉同名旧表再建的不算: 那是重建已有的表."""
    created: dict[str, int] = {}
    dropped: dict[str, int] = {}
    for node in ast.walk(tree):
        kind = _method(node)
        if not (isinstance(node, ast.Call) and kind in ("create_table", "drop_table") and node.args):
            continue
        if name := tables.of(node.args[0]):
            lines = created if kind == "create_table" else dropped
            lines[name] = min(node.lineno, lines.get(name, node.lineno))
    for line, text in _strings(tree):
        if match := CREATE.match(text):
            created.setdefault(match[1], line)
    return {name for name, line in created.items() if name not in dropped or dropped[name] > line}


def _fills_new_columns(sql: str, added: set[tuple[str | None, str]]) -> bool:
    """只给本次新加的列填固定默认值的 UPDATE."""
    match = FILL.match(sql)
    if match is None:
        return False
    assigns = [ASSIGN.match(part) for part in match["sets"].split(",")]
    return all(a is not None and (match["table"], a[1]) in added for a in assigns)


def changes_data(source: str) -> bool:
    """迁移的 ``upgrade`` 有没有改已有数据或删表删列; 只加列加表、给本次新建的表填数据不算."""
    tree = _upgrade_body(ast.parse(source))
    tables = _Tables(tree)
    new = _new_tables(tree, tables)
    columns = _column_calls(tree, tables)
    added: set[tuple[str | None, str]] = set()
    for call, table_name in columns.items():
        if _method(call) == "add_column":
            added |= {
                (table_name, c.args[0].value)
                for c in ast.walk(call)
                if isinstance(c, ast.Call)
                and _method(c) == "Column"
                and c.args
                and isinstance(c.args[0], ast.Constant)
                and isinstance(c.args[0].value, str)
            }
        elif table_name not in new:
            return True
    for _, text in _strings(tree):
        if not (SQL.match(text) or CTE.match(text)) or _fills_new_columns(text, added):
            continue
        targets = TARGET.findall(text)
        if not targets or not set(targets) <= new:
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
        first = node.args[0] if node.args else None
        if isinstance(func, ast.Name) and func.id in imported:
            target = first
        elif not isinstance(func, ast.Attribute):
            continue
        elif func.attr in ("bulk_insert", "drop_table"):
            target = first
        else:
            # ``sa.update(t)`` 与 ``t.update()``; 带参数的 ``dict.update(...)`` / ``list.insert(...)`` 不算
            library = isinstance(func.value, ast.Name) and func.value.id in ("sa", "sqlalchemy")
            if func.attr not in WRITERS or not (library or not node.args):
                continue
            target = first if library else func.value
        if tables.of(target) not in new:
            return True
    return False


def _chain_only(node: ast.stmt) -> bool:
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        return False
    return all(isinstance(t, ast.Name) and t.id in _CHAIN_NAMES for t in targets)


def upgrade_code(source: str) -> str:
    """迁移里跟 ``upgrade`` 有关的代码, 不含排版、注释、文档字符串与迁移链编号; 用来认「改过代码」."""
    tree = _upgrade_body(ast.parse(source))
    tree.body = [node for node in tree.body if not _chain_only(node)]  # (fork) 合并时改接迁移链不算改代码
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.ClassDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                node.body = node.body[1:]
    return ast.dump(tree)


def migration_changes(root: Path, merge_base: str, head: str, changes: Sequence[Sequence[str]]) -> list[str]:
    """``changes``: (状态, 路径). 新增的迁移看有没有改数据; 改过的另要求代码确实变了."""
    why: list[str] = []
    for state, path in changes:
        if state not in ("A", "M") or not (path.startswith(MIGRATIONS) and path.endswith(".py")):
            continue
        source = git(root, "show", f"{head}:{path}")
        if state == "M" and upgrade_code(source) == upgrade_code(git(root, "show", f"{merge_base}:{path}")):
            continue
        if changes_data(source):
            kind = "" if state == "A" else " (改了已有的迁移)"
            why.append(f"迁移 {path.removeprefix(MIGRATIONS)} 有改数据的语句{kind}")
    return why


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


def rule_paths(root: Path, head: str, path: str, prefix: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """规则文件清单, 从 ``head`` 那个提交读, 不读工作树."""
    data = table(git(root, "show", f"{head}:{path}", check=False), path)
    return tuple(data.get(f"{prefix}_RULE_PATHS", ())), tuple(data.get(f"{prefix}_RULE_EXCLUDES", ()))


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
    actor = (
        git(root, "show", f"{merge_base}:{registration.ACTOR_REGISTRY}", check=False),
        git(root, "show", f"{head}:{registration.ACTOR_REGISTRY}", check=False),
    )
    why = new_registrations(registration, old, new, actor_diff, actor)
    why += migration_changes(root, merge_base, head, changes)
    unregistered = [
        label
        for label, (prefixes, excludes) in (
            ("影片", rule_paths(root, head, registration.REGISTRY, "MOVIE")),
            ("分类", rule_paths(root, head, registration.FACET_REGISTRY, "FACET")),
            ("演员", rule_paths(root, head, registration.ACTOR_PATHS, "ACTOR")),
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
