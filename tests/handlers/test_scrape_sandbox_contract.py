"""合同: ``ScrapeHandler._handle`` 里所有会写库 / 写盘 / 排任务的调用, 在离线重算的沙盒里都走不到.

用 AST 扫 ``_handle``: 凡是调用仓库的写方法 (``self._repo.<不在只读清单里的方法>``)、把 ``self._repo`` 交给会写库的函数、或调用已登记的写操作 (``WRITERS``),
这一处必须满足下列之一, 否则测试不过:

- 在 ``if sb is None ...:`` 的主体里, 或 ``if sb is not None:`` 的 ``else`` 里 (沙盒里不走);
- 在 ``_handle`` 顶层那条 ``if sb is not None: ... return`` (交出沙盒结果、提前返回) **之后** (沙盒里走不到).

把 ``self._repo`` 交给一个没登记的函数也算违规: 新加调用时要先决定它是只读 (登记进 ``READ_ONLY_CALLEES``) 还是会写 (登记进 ``WRITERS`` 并挂上保护).
"""

from __future__ import annotations

import ast
from pathlib import Path

SCRAPE = Path(__file__).resolve().parents[2] / "src" / "amane" / "handlers" / "scrape.py"

READ_PREFIXES = ("get_", "list_", "has_", "count_", "find_", "load_")
READ_METHODS = {
    "actor_ids_by_name",
    "actor_ids_by_match_key",
    "actor_male_names",
    "actor_strong_links",
    "actor_entities_with_ambiguity",
    "actor_match_keys",
    "approved_costar_names",
    "revoked_costar_names",
    "costar_identity_check",
    "copy_duration",
    "unresolved_rescue_failures",
}
READ_ONLY_CALLEES = {"apply_witness_fallback", "build_file_witness"}
"""把 ``self._repo`` 交进去、但只读库 (查证据、回退取值只改内存里的结果) 的函数."""
WRITERS = {
    # 仓库方法以外的写操作 (写库 / 写来源库 / 写第二层 / 排任务 / 下载落盘)
    "self._record_sources",
    "self._record_lineage",
    "self._release_stale_locks",
    "self._reopen_invalid_release",
    "self._review_covers",
    "self._auto_organize_followups",
    "self._actor_scrape_followups",
    "ensure_oshash",
    "finalize_media_file",
    "check_durations",
    "release_completed_copy",
    "queue_performer_flag_recompute",
    "record_provenance_by_stage",
    "record_rescue_report",
    "update_identity",
    "attach_scope_metadata",
    "materialize_images",
    "run_stills_round",
}


def _handle_fn() -> ast.AsyncFunctionDef:
    tree = ast.parse(SCRAPE.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ScrapeHandler")
    return next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_handle")


def _stop_index(fn: ast.AsyncFunctionDef) -> int:
    for i, stmt in enumerate(fn.body):
        if (
            isinstance(stmt, ast.If)
            and ast.unparse(stmt.test) == "sb is not None"
            and any(isinstance(n, ast.Return) for n in stmt.body)
            and "sb.outcome" in ast.unparse(stmt)
        ):
            return i
    raise AssertionError("_handle 顶层没有交出沙盒结果并提前返回的 `if sb is not None:`")


def _is_sb_none_branch(test: ast.expr) -> bool:
    """``sb is None`` 或 ``sb is None and ...`` (主体里 sb 一定是 None)."""
    parts = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
    return any(ast.unparse(part) == "sb is None" for part in parts)


def _guarded(node: ast.AST, parents: dict[ast.AST, ast.AST], stopped: set[ast.AST]) -> bool:
    cur = node
    while cur in parents:
        parent = parents[cur]
        if parent in stopped:
            return True
        if isinstance(parent, ast.If):
            text = ast.unparse(parent.test)
            in_body = any(cur is stmt for stmt in parent.body)
            in_else = any(cur is stmt for stmt in parent.orelse)
            if in_body and _is_sb_none_branch(parent.test):
                return True
            if in_else and text == "sb is not None":
                return True
        cur = parent
    return False


def _violations(fn: ast.AsyncFunctionDef) -> tuple[list[str], int]:
    stop = _stop_index(fn)
    stopped: set[ast.AST] = set(fn.body[stop + 1 :])
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(fn):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    found: list[str] = []
    checked = 0
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        callee = ast.unparse(node.func)
        passes_repo = any(ast.unparse(a) == "self._repo" for a in [*node.args, *(k.value for k in node.keywords)])
        write_method = callee.startswith("self._repo.") and not (
            callee.removeprefix("self._repo.").startswith(READ_PREFIXES)
            or callee.removeprefix("self._repo.") in READ_METHODS
        )
        if callee in WRITERS or write_method:
            checked += 1
            if not _guarded(node, parents, stopped):
                found.append(f"第 {node.lineno} 行 {callee}(...) 会写库 / 排任务, 却没有挂 `sb is None` 的保护")
        elif passes_repo and callee not in READ_ONLY_CALLEES and not callee.startswith("self._repo."):
            found.append(
                f"第 {node.lineno} 行 {callee}(self._repo, ...) 没有登记 (只读就进 READ_ONLY_CALLEES, 会写就进 WRITERS 并挂保护)"
            )
    return found, checked


def test_every_write_in_handle_is_off_in_the_sandbox() -> None:
    found, checked = _violations(_handle_fn())
    assert checked >= 20, "扫描器没认出 _handle 里已知的写操作"
    assert found == []


def test_scanner_flags_an_unguarded_write() -> None:
    src = (
        "async def _handle(self):\n"
        "    sb = current_sandbox()\n"
        "    await self._repo.mark_raw_stale(1)\n"
        "    if sb is not None:\n"
        "        sb.outcome = 1\n"
        "        return 2\n"
        "    await self._repo.upsert_metadata(1)\n"
    )
    fn = ast.parse(src).body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    found, checked = _violations(fn)
    assert checked == 2
    assert len(found) == 1 and "mark_raw_stale" in found[0]
