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
    "actor_match_entities",
    "approved_costar_names",
    "revoked_costar_names",
    "costar_identity_check",
    "costar_male_names",
    "costar_split_names",  # (fork) 只读拆分记录
    "copy_duration",
    "unresolved_rescue_failures",
    "maker_lexicon",  # 只读: 读库里已有的片商写法词表 (短时间共用缓存), 不写库
    "series_census",  # 只读: 读库里各片网上来源快照的系列 / 片名统计 (短时间共用缓存), 不写库
}
READ_ONLY_CALLEES = {
    "apply_witness_fallback",
    "build_file_witness",
    "_CostarChecker",  # (fork, Q563) 只读身份核对; 联网取作品表在沙盒 / 离线里关掉 (``online``)
    "hold_values_for_pending_identity",
    "library_preferred_ids",
    "pinned_for_scrape",  # (fork) 只读用户指定的详情页
    "cover_not_obtained",  # (fork) 只读资源记录, 判封面候选有没有真下到
    "apply_compilation_tag",  # (fork) 只读合集识别的结果, 标签改在内存里的结果上
    "apply_crack_tags",  # (fork) 只读影片的文件, 标签改在内存里的结果上
}
"""把 ``self._repo`` 交进去、但只读库 (查证据、回退取值只改内存里的结果) 的函数."""
WRITERS = {
    "note_source_gaps",  # (fork)
    # 仓库方法以外的写操作 (写库 / 写来源库 / 写第二层 / 排任务 / 下载落盘)
    "self._record_sources",
    "self._record_lineage",
    "self._note_translation_health",  # 告警 / 翻译健康记录
    "rec.write_raw_cache",  # 写缓存快照
    "self._release_stale_locks",
    "self._reopen_invalid_release",
    "self._review_covers",
    "self._auto_organize_followups",
    "self._actor_scrape_followups",
    "ensure_oshash",
    "finalize_media_file",
    "check_durations",
    "_register_library_duplicates",  # (fork) 库内重复登记进重复审核
    "release_completed_copy",
    "queue_performer_flag_recompute",
    "record_provenance_by_stage",
    "record_rescue_report",
    "note_online_scrape",  # (fork) 缺必需项的片记下答复过的站
    "update_identity",
    "attach_scope_metadata",
    "materialize_images",
    "run_stills_round",
    "run_cover_round",  # (fork) 封面兜底回合: 请求兜底站、下载、写第一层
    "save_crack_tags",  # (fork) 把文件记成破解, 登记模型名的类别
}


WRITER_PREFIXES = {
    # 仓库以外的写入口: 前缀 -> 只读的属性 / 方法 (其余都按写算)
    "self._resource_store.": {"data_dir"},
    "sources_runtime.": {"get_store"},
    "lineage_runtime.": {"get_store"},
}
"""来源库 / 第二层 / 资源库等仓库以外的存储: 调用它们也要挂 ``sb is None`` 保护 (只读入口列在值里)."""
HELPER_EXEMPT: dict[str, str] = {
    "self._canonicalize_tags": "内部按 current_sandbox() 决定 record_unknown / persist_translations, 沙盒与离线采用都不写",
    "self._unresolved_siblings": "内部按传入的 sb 决定: 沙盒里只登记 ``identity_review`` 被拦, 不写身份待审",
    "self._series_catalog_name": "只读系列目录 (``series_catalog_mgstage_name``), 不写库",
}
"""``_handle`` 里不受保护地调用、但自己会在内部区分沙盒的同类辅助方法 (给出理由)."""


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
        if isinstance(node, ast.Attribute) and ast.unparse(node) == "self._store_repo":
            found.append(
                f"第 {node.lineno} 行直接用了 self._store_repo: 要用 self._repo (沙盒里是只读代理, 写入抛 SandboxWriteBlocked)"
            )
        if not isinstance(node, ast.Call):
            continue
        callee = ast.unparse(node.func)
        passes_repo = any(ast.unparse(a) == "self._repo" for a in [*node.args, *(k.value for k in node.keywords)])
        write_method = callee.startswith("self._repo.") and not (
            callee.removeprefix("self._repo.").startswith(READ_PREFIXES)
            or callee.removeprefix("self._repo.") in READ_METHODS
        )
        prefixed = next((p for p in WRITER_PREFIXES if callee.startswith(p)), None)
        outside_write = prefixed is not None and callee.removeprefix(prefixed) not in WRITER_PREFIXES[prefixed]
        if callee in WRITERS or write_method or outside_write:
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


def _helper_methods(fn: ast.AsyncFunctionDef) -> dict[str, ast.AsyncFunctionDef | ast.FunctionDef]:
    tree = ast.parse(SCRAPE.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ScrapeHandler")
    return {
        f"self.{n.name}": n for n in cls.body if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef) and n is not fn
    }


def _helper_violations(fn: ast.AsyncFunctionDef) -> list[str]:
    """``_handle`` 里**没挂保护**就调用的 ``self.<辅助方法>``: 它们的方法体里不能有未保护的写操作 (仓库写方法 / 登记的写函数 / 仓库以外的存储写入口).
    辅助方法内部靠 ``sb`` / ``current_sandbox()`` 自行保护的, 要登记进 ``HELPER_EXEMPT`` 并写明理由."""
    stop = _stop_index(fn)
    stopped: set[ast.AST] = set(fn.body[stop + 1 :])
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(fn):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    helpers = _helper_methods(fn)
    found: list[str] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        callee = ast.unparse(node.func)
        if callee not in helpers or callee in WRITERS or callee in HELPER_EXEMPT or _guarded(node, parents, stopped):
            continue
        for inner in ast.walk(helpers[callee]):
            if not isinstance(inner, ast.Call):
                continue
            name = ast.unparse(inner.func)
            repo_write = name.startswith("self._repo.") and not (
                name.removeprefix("self._repo.").startswith(READ_PREFIXES)
                or name.removeprefix("self._repo.") in READ_METHODS
            )
            prefixed = next((p for p in WRITER_PREFIXES if name.startswith(p)), None)
            outside = prefixed is not None and name.removeprefix(prefixed) not in WRITER_PREFIXES[prefixed]
            if name in WRITERS or repo_write or outside:
                found.append(
                    f"第 {node.lineno} 行 {callee}(...) 没有保护, 它的方法体里 (第 {inner.lineno} 行) 有写操作 {name}(...): "
                    "给调用挂 `sb is None` 保护, 或登记进 WRITERS / HELPER_EXEMPT"
                )
    return found


def test_unguarded_helper_methods_called_from_handle_do_not_write() -> None:
    assert _helper_violations(_handle_fn()) == []


def _fn(src: str) -> ast.AsyncFunctionDef:
    fn = ast.parse(src).body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    return fn


_STOP = "    if sb is not None:\n        sb.outcome = 1\n        return 2\n"


def test_scanner_flags_store_repo_and_outside_store_writes() -> None:
    src = (
        "async def _handle(self):\n"
        "    sb = current_sandbox()\n"
        "    self._store_repo.upsert_metadata(1)\n"
        "    sources_runtime.get_store().record(1)\n"
        "    self._resource_store.put(1)\n"
        "    rec.write_raw_cache({})\n" + _STOP + "    self._resource_store.put(2)\n"
    )
    found, checked = _violations(_fn(src))
    text = "\n".join(found)
    assert "self._store_repo" in text
    assert "self._resource_store.put" in text and "rec.write_raw_cache" in text
    assert checked >= 3
    # 只读入口 (data_dir / get_store) 不算写
    ok = (
        "async def _handle(self):\n"
        "    sb = current_sandbox()\n"
        "    x = self._resource_store.data_dir\n"
        "    y = sources_runtime.get_store()\n" + _STOP
    )
    assert _violations(_fn(ok))[0] == []
