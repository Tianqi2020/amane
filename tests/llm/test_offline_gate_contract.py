"""合同: 每个会发模型请求的函数都必须先过模型闸门 (``llm/offline.py::check``).

扫 ``src/amane`` 的 AST: 调用 ``model_request(`` 或本机 CLI 客户端 (``self._client.ask`` / ``.ask_answer``) 的函数, 函数体里要在第一次这类调用
之前就有 ``offline.check(...)``. 新增一个模型调用点而没接闸门, 这个测试就不过 (离线重算就可能悄悄发出模型请求).
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "amane"
# 助理对话 / 会话命名是用户本人在界面里发起的聊天, 不在刮削与重算的管线里.
EXEMPT_DIRS = {"agent", "api"}
CLI_RECEIVERS = {"self._client", "client", "self.client"}


def _is_model_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "model_request"
    if isinstance(func, ast.Attribute) and func.attr in {"ask", "ask_answer"}:
        return ast.unparse(func.value) in CLI_RECEIVERS
    return False


def _is_check(node: ast.Call) -> bool:
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr == "check" and ast.unparse(func.value) == "offline"


def _functions(tree: ast.AST) -> list[ast.AsyncFunctionDef | ast.FunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def _own_calls(fn: ast.AsyncFunctionDef | ast.FunctionDef) -> list[ast.Call]:
    """函数自己体内的调用 (不含嵌套函数里的)."""
    out: list[ast.Call] = []
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(node, ast.Call):
            out.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return out


def _violations() -> tuple[list[str], int]:
    found: list[str] = []
    sites = 0
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel.parts[0] in EXEMPT_DIRS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in _functions(tree):
            calls = _own_calls(fn)
            model_calls = sorted(c.lineno for c in calls if _is_model_call(c))
            if not model_calls:
                continue
            sites += len(model_calls)
            checks = [c.lineno for c in calls if _is_check(c)]
            if not checks or min(checks) > model_calls[0]:
                found.append(f"{rel.as_posix()}:{fn.name} (第 {model_calls[0]} 行) 发模型请求之前没有 offline.check()")
    return found, sites


def test_every_model_call_site_goes_through_the_gate() -> None:
    found, sites = _violations()
    assert sites >= 8, (
        "扫描器没认出已知的模型调用点 (translator / adjudicator / genre_judge / facet_dedup 的 API 与 CLI 两种)"
    )
    assert found == []


def test_scanner_flags_an_ungated_call() -> None:
    tree = ast.parse(
        "async def f():\n    await model_request(m, x)\n\nasync def g():\n    offline.check('a')\n    await model_request(m, x)\n"
    )
    flagged = []
    for fn in _functions(tree):
        calls = _own_calls(fn)
        mc = [c.lineno for c in calls if _is_model_call(c)]
        ck = [c.lineno for c in calls if _is_check(c)]
        if mc and (not ck or min(ck) > mc[0]):
            flagged.append(fn.name)
    assert flagged == ["f"]
