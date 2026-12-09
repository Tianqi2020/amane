"""设置总表: 每个设置叶子字段必须登记为 BEHAVIOR / EXEMPT / PENDING 之一 (台账 Q55–Q61 防再犯).

登记表与登记方法见 ``settings_coverage.py``.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

from tests.config import settings_coverage as cov

_ROOT = Path(__file__).resolve().parents[2]

_HOW_TO_REGISTER = (
    "登记方法见 tests/config/settings_coverage.py 顶部说明: 为该字段补一条「改值后行为确实变化」的测试, "
    "把测试节点登记到 BEHAVIOR; 没有行为分支的写入 EXEMPT 并给出具体理由. 不得为逃避补测而新增 PENDING."
)


def _registered() -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {}
    for label, table in (("BEHAVIOR", cov.BEHAVIOR), ("EXEMPT", cov.EXEMPT), ("PENDING", cov.PENDING)):
        for field in table:
            seen.setdefault(field, []).append(label)
    return seen


@cache
def _test_functions(path: str) -> frozenset[tuple[str, str]]:
    """文件内全部 (类名, 函数名); 模块级函数的类名为空串."""
    tree = ast.parse((_ROOT / path).read_text(encoding="utf-8"))
    found: set[tuple[str, str]] = set()

    def visit(body: list[ast.stmt], owner: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, node.name)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                found.add((owner, node.name))

    visit(tree.body, "")
    return frozenset(found)


def test_every_leaf_field_is_registered_exactly_once() -> None:
    leaves = cov.all_leaf_fields()
    assert len(leaves) == len(set(leaves)), "叶子字段路径重复"
    registered = _registered()

    missing = [field for field in leaves if field not in registered]
    assert not missing, f"以下设置字段没有登记: {missing}. {_HOW_TO_REGISTER}"

    twice = {field: labels for field, labels in registered.items() if len(labels) > 1}
    assert not twice, f"以下字段同时出现在多个登记表中, 只能属于一类: {twice}"


def test_registered_fields_exist() -> None:
    leaves = set(cov.all_leaf_fields())
    stale = sorted(field for field in _registered() if field not in leaves)
    assert not stale, f"以下登记的字段已不存在, 请从登记表删除 (字段被删除或改名时同步更新登记): {stale}"


def test_behavior_nodes_exist() -> None:
    problems: list[str] = []
    for field, nodes in cov.BEHAVIOR.items():
        if not nodes:
            problems.append(f"{field}: BEHAVIOR 至少登记一个测试节点")
        for node in nodes:
            path, _, rest = node.partition("::")
            if not (_ROOT / path).is_file():
                problems.append(f"{field}: 文件不存在 {path}")
                continue
            *classes, func = rest.split("::")
            func = func.split("[", 1)[0]  # 参数化用例按函数名匹配
            if (classes[0] if classes else "", func) not in _test_functions(path):
                problems.append(f"{field}: 找不到 {node}")
    assert not problems, "BEHAVIOR 登记的测试节点无效:\n" + "\n".join(problems)


def test_exempt_reasons_are_concrete() -> None:
    short = [field for field, reason in cov.EXEMPT.items() if len(reason.strip()) < 10]
    assert not short, f"EXEMPT 须写出具体理由: {short}"


def test_pending_matches_limit() -> None:
    assert len(cov.PENDING) == cov.PENDING_LIMIT, (
        f"PENDING 有 {len(cov.PENDING)} 条, 与上限 {cov.PENDING_LIMIT} 不等. "
        "PENDING 只许减少: 新字段不得登记为 PENDING; 补上行为测试的字段移到 BEHAVIOR 后, "
        "PENDING 减少了就同步调低 PENDING_LIMIT."
    )
