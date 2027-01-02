"""测试等待写法的守卫检查 (Q292, Q293, Q294, Q475): 只读 tests/ 下的源码, 不跑被查的用例."""

from __future__ import annotations

import ast
import warnings
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@cache
def _tree(path: Path) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)  # 转义写法不归这里查
        return ast.parse(path.read_text(encoding="utf-8"), str(path))


def _function(rel: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    found = [
        node
        for node in ast.walk(_tree(ROOT / rel))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name
    ]
    assert len(found) == 1, f"{rel} 里 {name} 有 {len(found)} 个"
    return found[0]


_ASYNC_SLEEP = "asyncio.sleep"
_BLOCKING_SLEEPS = ("time.sleep", "sleep")
_DEADLINE_WORDS = ("monotonic", "deadline")


def _calls(node: ast.AST, names: tuple[str, ...]) -> bool:
    return any(isinstance(c, ast.Call) and ast.unparse(c.func) in names for c in ast.walk(node))


def _unbounded_sleep_loops(tree: ast.Module) -> list[int]:
    """带 sleep 又没有时限的 ``while`` 的行号.

    时限认两种: 循环里自己比截止时刻; 或本函数内套着 ``async with asyncio.timeout(...)`` (只对让出事件循环的
    循环有效, 里面是 ``time.sleep`` 的取消不掉). ``while True`` 且没有 ``break`` / ``return`` 的是陪跑的计时协程,
    不在等什么, 不算.
    """
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []
    for loop in ast.walk(tree):
        if not isinstance(loop, ast.While) or not _calls(loop, (_ASYNC_SLEEP, *_BLOCKING_SLEEPS)):
            continue
        forever = isinstance(loop.test, ast.Constant) and bool(loop.test.value)
        if forever and not any(isinstance(n, ast.Break | ast.Return) for n in ast.walk(loop)):
            continue
        if any(word in ast.unparse(loop) for word in _DEADLINE_WORDS):
            continue
        node: ast.AST = loop
        cancelled_in_time = False
        while node in parents and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            node = parents[node]
            if isinstance(node, ast.AsyncWith):
                cancelled_in_time |= any(
                    ast.unparse(item.context_expr).startswith("asyncio.timeout(") for item in node.items
                )
        if not cancelled_in_time or _calls(loop, _BLOCKING_SLEEPS):
            found.append(loop.lineno)
    return sorted(found)


def test_q475_no_sleep_loop_without_a_limit() -> None:
    """Q475: 带 sleep 的等待循环一律有时限, 超时能报出是哪条 (优先用 ``tests.helpers.wait_until``)."""
    found = [
        f"{path.relative_to(ROOT).as_posix()}:{line}"
        for path in sorted((ROOT / "tests").rglob("*.py"))
        for line in _unbounded_sleep_loops(_tree(path))
    ]
    assert found == []


_POLL = "while not done():\n            await asyncio.sleep(0)"
_RULE_SAMPLES = {
    "bare": (f"async def f():\n    if True:\n        {_POLL}\n", True),
    "timeout-context": (f"async def f():\n    async with asyncio.timeout(5):\n        {_POLL}\n", False),
    "nested-function": (
        "async def f():\n    async with asyncio.timeout(5):\n        async def g():\n"
        "            while not done():\n                await asyncio.sleep(0)\n",
        True,
    ),
    "blocking-sleep": (
        "async def f():\n    async with asyncio.timeout(5):\n        while not done():\n            time.sleep(1)\n",
        True,
    ),
    "deadline": ("def f():\n    while time.monotonic() < end:\n        time.sleep(1)\n", False),
    "ticker": ("async def f():\n    while True:\n        await asyncio.sleep(0)\n", False),
    "while-true-break": (
        "async def f():\n    while True:\n        await asyncio.sleep(0)\n        if done():\n            break\n",
        True,
    ),
}


@pytest.mark.parametrize(("source", "flagged"), _RULE_SAMPLES.values(), ids=_RULE_SAMPLES.keys())
def test_q475_the_limit_rule_tells_loops_apart(source: str, flagged: bool) -> None:
    """Q475: 上面那条规则认得出哪种循环没有时限."""
    assert bool(_unbounded_sleep_loops(ast.parse(source))) is flagged


# Q475 点名的各处: 用例 -> 现在应有的写法
_SITES = [
    ("api/test_auto_file_marks.py", "test_task_rereads_library_after_getting_lock", "wait_until("),
    ("api/test_config_routes.py", "test_update_preserves_worker_functionality", "wait_until("),
    (
        "api/test_site_account_routes.py",
        "test_login_window_of_a_site_without_other_accounts_keeps_the_site_proxy",
        "wait_until(",
    ),
    ("api/test_ws.py", "test_emit_creates_event", "assert "),
    ("cloud115/repack/test_runner.py", "test_cancel_keeps_unfinished_rows", "wait_until("),
    ("compilation/test_sound_prints.py", "test_a_program_that_cannot_be_ended_is_left_behind", "wait_until("),
    ("db/test_facets.py", "test_ensure_user_tags_reuses_row_committed_by_concurrent_writer", "waiting.wait()"),
    ("forum/test_offscreen.py", "test_guard_starts_before_browser_and_stops_after_close", "wait_until("),
    ("forum/test_offscreen.py", "test_guard_thread_survives_errors_and_stops_on_event", "wait_for("),
    ("forum/test_offscreen.py", "test_guarded_holds_until_gate_is_released", "wait_until("),
    ("handlers/test_cleanup.py", "test_missing_file_exists_does_not_block_event_loop", "release.wait("),
    ("handlers/test_discard.py", "test_discard_cancel_while_packing_leaves_originals", "wait_until("),
    ("handlers/test_video_duration.py", "test_backfill_resumes_after_cancel", "wait_until("),
    ("handlers/test_write_edges.py", "test_sync_reads_file_list_after_taking_the_lock", "wait_until("),
    ("handlers/test_write_edges.py", "test_sync_reads_film_names_after_taking_the_lock", "wait_until("),
    ("llm/test_retry.py", "test_retry_transport_does_not_retry_cancel", "wait_until("),
    ("llm/test_translator.py", "test_max_concurrency_caps_in_flight_requests", "wait_until("),
    ("media/test_outputs_nfo.py", "test_write_nfo_record_survives_cancellation_of_the_awaiting_task", "wait_until("),
    ("observability/test_loop_watch.py", "test_quiet_when_nothing_blocks_and_thread_ends", "wait_until("),
    ("organize/test_legacy_cleanup.py", "test_execute_detects_same_size_rewrite_by_mtime", "st_mtime_ns"),
    ("scheduler/test_watcher_polling.py", "test_start_while_disconnected_then_resumes", "wait_for(lambda: share.down"),
    ("scheduler/test_watcher_startup.py", "test_start_does_not_wait_for_slow_watch", "slow.calls == []"),
    ("semantic/test_service.py", "test_background_reload_picks_up_written_vectors", "wait_until("),
    ("semantic/test_service.py", "test_reload_read_failure_keeps_the_old_index", "wait_until("),
    ("sources/test_backfill.py", "test_cancel_while_reading_archive_is_not_masked_by_close_value_error", "wait_until("),
    ("utils/test_settle.py", "test_a_nested_write_sees_the_outer_cancel", "wait_until("),
]


@pytest.mark.parametrize(("rel", "name", "expected"), _SITES, ids=[f"{s[0]}::{s[1]}" for s in _SITES])
def test_q475_listed_site_waits_for_the_condition(rel: str, name: str, expected: str) -> None:
    """Q475: 点名的用例按条件等, 不靠固定 sleep 的长短."""
    assert expected in ast.unparse(_function(f"tests/{rel}", name))


def test_q292_delete_library_alert_case_fixes_the_order_of_recompute() -> None:
    """Q292: 启动时的重算跑完再手挂告警, 删库后的后台重算换成替身, 不和断言抢先后."""
    source = ast.unparse(_function("tests/api/test_libraries.py", "test_delete_library_clears_alert"))
    assert "self._drain()" in source and "'refresh_scan_only_alerts'" in source
    assert source.index("self._drain()") < source.index("'refresh_scan_only_alerts'") < source.index("self._raise(")
    assert source.rindex("self._drain()") > source.index(".delete(")


def test_q293_stuck_log_write_case_warms_up_and_only_guards_against_hangs() -> None:
    """Q293: 打桩前先发一个热身请求 (现建路由不算进时限), 时限只用来防挂死."""
    source = ast.unparse(
        _function("tests/api/test_operation_log.py", "test_a_raising_request_does_not_wait_for_a_stuck_log_write")
    )
    assert "LOAD_TOLERANT_TIMEOUT" in source
    assert source.index("client.post(") < source.index("monkeypatch.setattr(")


def test_q294_deferred_retry_case_has_no_zero_retry_interval() -> None:
    """Q294: 重试间隔取 3600 秒并拨时钟; 取 0 时退回队列的任务会在同一轮里又被跑掉."""
    function = _function("tests/scheduler/test_transient_retry.py", "test_deferred_then_limited")
    source = ast.unparse(function)
    assert "3600" in source
    zeros = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.List | ast.Tuple)
        and len(node.elts) > 1
        and any(isinstance(e, ast.Constant) and e.value == 0 for e in node.elts)
    ]
    assert zeros == []
