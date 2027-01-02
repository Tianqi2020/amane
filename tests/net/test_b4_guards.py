"""(fork) 网络层与来源库的验收与守卫 (台账 Q413)."""

from __future__ import annotations

import ast
import asyncio
import io
import tokenize
from pathlib import Path
from typing import Any, cast

import pytest

import amane
from amane.forum import launcher
from amane.net import browser, login_window
from amane.net.browser import BrowserPool
from amane.net.site_session import SessionStore

_SRC = Path(amane.__file__).parent
_PACKAGES = ("net", "sources", "connections")
_REASONS = ("导入", "可选依赖", "进程")


def _modules() -> list[tuple[str, str, ast.Module]]:
    out = []
    for package in _PACKAGES:
        for path in sorted((_SRC / package).glob("*.py")):
            source = path.read_text(encoding="utf-8")
            out.append((f"{package}/{path.name}", source, ast.parse(source)))
    return out


def test_q413_request_budget_is_not_rewritten_on_every_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore(state_path=tmp_path / "state.json")
    saves: list[int] = []

    class _Budget:
        site = "x"
        hourly_limit = 240
        daily_limit = 0

        def record_hit(self, _now: float) -> None:
            return None

    monkeypatch.setattr(store, "_host_sessions", lambda _host: [_Budget()])
    monkeypatch.setattr(store, "_save_state", lambda: saves.append(1))

    async def run() -> None:
        for _ in range(50):
            store.record_request("a.test")
        store.flush()

    asyncio.run(run())

    assert 1 <= len(saves) <= 3


def test_q413_literal_getattr_is_not_used() -> None:
    found = [
        f"{name}:{node.lineno}"
        for name, _, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("getattr", "hasattr")
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and ast.unparse(node.args[0]) != "sys"  # ``sys.frozen``: 打包器的约定写法
    ]
    assert found == []


def _gives_reason(comment: str) -> bool:
    """仓库的写法是 ``# noqa: PLC0415  # 理由``."""
    _, marked, reason = comment.partition("noqa: PLC0415")
    return bool(marked and reason.strip(" #")) or any(word in comment for word in _REASONS)


def test_q413_function_level_imports_and_globals_say_why() -> None:
    """函数内 import 与 ``global`` 须在函数的文档串或就近注释里写明理由."""
    found = []
    for name, source, tree in _modules():
        lines = source.split("\n")
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        comments = {t.start[0]: t.string for t in tokens if t.type == tokenize.COMMENT}
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            needing = [n for n in ast.walk(function) if isinstance(n, ast.Import | ast.ImportFrom | ast.Global)]
            if not needing:
                continue
            if any(word in (ast.get_docstring(function) or "") for word in _REASONS):
                continue
            first = min(n.lineno for n in needing)
            above = function.lineno - 1  # 连函数上一行的注释
            nearby = [text for line, text in comments.items() if above <= line <= first and line <= len(lines)]
            if not any(_gives_reason(text) for text in nearby):
                found.append(f"{name}:{first} {function.name}")
    assert found == []


def test_q413_display_check_is_written_once() -> None:
    assert launcher.has_display is login_window.has_desktop_display


def test_q413_two_different_retry_after_helpers_do_not_share_a_name() -> None:
    assert not hasattr(browser, "parse_retry_after")


def test_q413_no_private_imports_from_http() -> None:
    tree = ast.parse((_SRC / "net" / "proxy_pool.py").read_bytes())
    found = [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "http"
        for alias in node.names
        if alias.name.startswith("_")
    ]
    assert found == []


def test_q413_dead_accessors_are_gone() -> None:
    from amane.connections import collector
    from amane.net.corner_window import CornerWindowBackend
    from amane.sources import resource_context

    left = [
        name
        for owner, name in (
            (cast("Any", CornerWindowBackend), "pending_scopes"),
            (cast("Any", BrowserPool), "pause_remaining"),
            (collector, "reset_probe_cache"),
            (resource_context, "current_context"),
        )
        if hasattr(owner, name)
    ]
    assert left == []
