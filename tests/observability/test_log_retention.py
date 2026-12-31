"""日志保留: 总量以内全留、超过后按天数删、超上限删最旧; 活动任务与当前日志不动; 设置取值改变行为."""

import os
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from pydantic import ValidationError

from amane.config.manager import LoggingConfig, SizeUnit, size_bytes
from amane.observability import log_retention
from amane.observability.log_retention import LogEntry, collect, plan

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
KB = 1024


def _write(path: Path, size: int, days_old: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    ts = (NOW - timedelta(days=days_old)).timestamp()
    os.utime(path, (ts, ts))


def _entry(name: str, size: int, days_old: float) -> LogEntry:
    return LogEntry(Path(name), size, (NOW - timedelta(days=days_old)).timestamp())


@pytest.mark.parametrize(
    ("entries", "total", "days", "keep_below", "max_total", "expect"),
    [
        pytest.param([_entry("a", 10, 30)], 50, 7, 100, 1000, [], id="under-keep-below-keeps-even-old"),
        pytest.param(
            [_entry("a", 40, 30), _entry("b", 40, 20), _entry("c", 40, 1)],
            200,
            7,
            100,
            1000,
            ["a", "b"],
            id="over-keep-below-drops-expired-oldest-first",
        ),
        pytest.param(
            [_entry("a", 60, 30), _entry("b", 60, 20), _entry("c", 40, 1)],
            200,
            7,
            150,
            1000,
            ["a"],
            id="stops-once-back-under-keep-below",
        ),
        pytest.param(
            [_entry("a", 40, 3), _entry("b", 40, 2), _entry("c", 40, 1)],
            200,
            7,
            100,
            1000,
            [],
            id="nothing-expired-between-limits-keeps-all",
        ),
        pytest.param(
            [_entry("a", 40, 3), _entry("b", 40, 2), _entry("c", 40, 1)],
            200,
            7,
            100,
            130,
            ["a", "b"],
            id="over-max-drops-oldest-regardless-of-age",
        ),
        pytest.param(
            [_entry("a", 40, 30), _entry("b", 40, 2), _entry("c", 40, 1)],
            200,
            7,
            150,
            120,
            ["a", "b"],
            id="expired-first-then-max",
        ),
        pytest.param([], 500, 7, 100, 200, [], id="nothing-deletable"),
        pytest.param([_entry("a", 40, 7.01)], 200, 7, 100, 1000, ["a"], id="just-past-cutoff"),
        pytest.param([_entry("a", 40, 6.99)], 200, 7, 100, 1000, [], id="just-inside-cutoff"),
    ],
)
def test_plan(
    entries: list[LogEntry], total: int, days: int, keep_below: int, max_total: int, expect: list[str]
) -> None:
    chosen = plan(entries, total, retention_days=days, keep_below=keep_below, max_total=max_total, now=NOW)
    assert [e.path.name for e in chosen] == expect


def _tree(log_dir: Path) -> None:
    _write(log_dir / "app.log", 5 * KB, 0)
    _write(log_dir / "app.log.1", 5 * KB, 20)
    _write(log_dir / "request.log.2", 5 * KB, 2)
    _write(log_dir / "tasks" / "task-1" / "task.log", 10 * KB, 30)
    _write(log_dir / "tasks" / "task-2" / "task.log", 10 * KB, 30)  # 执行中: 不动
    _write(log_dir / "tasks" / "task-3" / "task.log", 10 * KB, 1)
    _write(log_dir / "tasks" / "notes.txt", 1 * KB, 30)
    _write(log_dir / "archive" / "20261201-000000" / "app.log", 20 * KB, 14)
    _write(log_dir / "unrelated.txt", 1 * KB, 30)


def test_collect_lists_only_deletable_entries(tmp_path: Path) -> None:
    _tree(tmp_path)
    entries, total = collect(tmp_path, active_task_ids={2})
    names = sorted(str(e.path.relative_to(tmp_path)).replace("\\", "/") for e in entries)
    assert names == ["app.log.1", "archive/20261201-000000", "request.log.2", "tasks/task-1", "tasks/task-3"]
    assert total == (5 + 5 + 5 + 10 + 10 + 10 + 1 + 20 + 1) * KB


def _settings(days: int = 7, keep_below_kb: float = 1, max_total_kb: float = 10_000) -> LoggingConfig:
    return LoggingConfig(
        retention_days=days,
        keep_below_value=keep_below_kb,
        keep_below_unit="KB",
        max_total_value=max_total_kb,
        max_total_unit="KB",
    )


@pytest.mark.parametrize(
    ("settings", "removed"),
    [
        # 总量 67 KB 在 100 KB 以内: 全部保留.
        pytest.param(_settings(keep_below_kb=100), set(), id="keep_below-covers-everything"),
        # 超过 1 KB: 早于 7 天的都删 (task-2 执行中不动, 当前 app.log 不动).
        pytest.param(_settings(), {"app.log.1", "tasks/task-1", "archive"}, id="retention-7-days"),
        # 天数放宽到 25 天: 只剩 30 天前的 task-1 过期.
        pytest.param(_settings(days=25), {"tasks/task-1"}, id="retention-25-days"),
        # 上限 30 KB: 过期的删完 (剩 32 KB) 仍超, 再从最旧的删 (request.log.2 是 2 天前, task-3 是 1 天前).
        pytest.param(
            _settings(max_total_kb=30),
            {"app.log.1", "tasks/task-1", "archive", "request.log.2"},
            id="max_total-drops-recent-too",
        ),
    ],
)
def test_apply_follows_settings(tmp_path: Path, settings: LoggingConfig, removed: set[str]) -> None:
    _tree(tmp_path)
    before = {"app.log", "app.log.1", "request.log.2", "tasks/task-1", "tasks/task-2", "tasks/task-3", "archive"}
    outcome = log_retention.apply(tmp_path, settings, active_task_ids={2}, now=NOW)
    left = {p for p in before if (tmp_path / p).exists()}
    assert before - left == removed
    assert (tmp_path / "app.log").exists() and (tmp_path / "tasks" / "task-2").exists()
    assert outcome.errors == []
    sizes = {"app.log.1": 5 * KB, "tasks/task-1": 10 * KB, "archive": 20 * KB, "request.log.2": 5 * KB}
    assert outcome.total_after == outcome.total_before - sum(sizes[name] for name in removed)


def test_archive_only_launcher_named_batches_are_deletable(tmp_path: Path) -> None:
    """log_dir 被指到公用目录、里面恰好有个 archive 文件夹时, 不认识的子项只计总量、不删."""
    _write(tmp_path / "archive" / "20261209-012342" / "app.log", 4 * KB, 30)
    _write(tmp_path / "archive" / "my-photos" / "a.jpg", 8 * KB, 30)
    _write(tmp_path / "archive" / "20261209-012342.zip", 2 * KB, 30)
    _write(tmp_path / "archive" / "notes.txt", 1 * KB, 30)
    entries, total = collect(tmp_path, active_task_ids=set())
    assert [e.path.name for e in entries] == ["20261209-012342"]
    assert total == 15 * KB
    outcome = log_retention.apply(tmp_path, _settings(), active_task_ids=set(), now=NOW)
    assert [p.name for p in outcome.removed] == ["20261209-012342"]
    assert (tmp_path / "archive" / "my-photos" / "a.jpg").exists()
    assert (tmp_path / "archive" / "20261209-012342.zip").exists()
    assert (tmp_path / "archive" / "notes.txt").exists()


def test_recent_entries_are_never_removed(tmp_path: Path) -> None:
    """修改时间在 10 分钟内的条目 (可能是快照之后才开始写的任务) 不删, 哪怕总量超上限."""
    _write(tmp_path / "tasks" / "task-9" / "task.log", 50 * KB, 5 / 1440)  # 5 分钟前
    _write(tmp_path / "tasks" / "task-8" / "task.log", 50 * KB, 15 / 1440)  # 15 分钟前
    _write(tmp_path / "app.log.1", 50 * KB, 1 / 1440)
    outcome = log_retention.apply(tmp_path, _settings(max_total_kb=10), active_task_ids=set(), now=NOW)
    assert sorted(p.name for p in outcome.removed) == ["task-8"]
    assert (tmp_path / "tasks" / "task-9").exists() and (tmp_path / "app.log.1").exists()
    assert outcome.total_after == 100 * KB


def test_plan_is_not_quadratic() -> None:
    entries = [_entry(f"e{i}", 1, 30 + i / 1000) for i in range(40_000)]
    started = time.perf_counter()
    chosen = plan(entries, 40_000, retention_days=7, keep_below=100, max_total=10, now=NOW)
    assert time.perf_counter() - started < 5
    assert len(chosen) == 39_990


def test_missing_log_dir_is_noop(tmp_path: Path) -> None:
    outcome = log_retention.apply(tmp_path / "nope", _settings(), active_task_ids=set(), now=NOW)
    assert outcome.removed == [] and outcome.total_before == 0


@pytest.mark.parametrize(
    ("value", "unit", "expect"),
    [(1, "KB", 1024), (1.5, "MB", 1572864), (30, "GB", 30 * 1024**3)],
)
def test_size_bytes(value: float, unit: SizeUnit, expect: int) -> None:
    assert size_bytes(value, unit) == expect


def test_defaults() -> None:
    cfg = LoggingConfig()
    assert (cfg.retention_days, cfg.keep_below_bytes, cfg.max_total_bytes) == (7, 1024**3, 30 * 1024**3)


@pytest.mark.parametrize(
    ("kwargs", "ok"),
    [
        pytest.param(
            {"keep_below_value": 2, "keep_below_unit": "GB", "max_total_value": 1, "max_total_unit": "GB"},
            False,
            id="keep-above-max",
        ),
        pytest.param(
            {"keep_below_value": 1024, "keep_below_unit": "MB", "max_total_value": 1, "max_total_unit": "GB"},
            True,
            id="equal-ok",
        ),
        pytest.param({"retention_days": 0}, False, id="zero-days"),
        pytest.param({"max_total_value": 0}, False, id="zero-max"),
        pytest.param({"keep_below_unit": "TB"}, False, id="bad-unit"),
        pytest.param({"max_total_value": float("inf")}, False, id="inf-max"),
        pytest.param({"keep_below_value": float("nan")}, False, id="nan-keep"),
        pytest.param({"max_total_value": 1e300}, False, id="huge-max"),
        pytest.param({"retention_days": 3651}, False, id="too-many-days"),
        pytest.param({"max_total_value": 10 * 1024**3, "max_total_unit": "KB"}, True, id="max-10tb-in-kb"),
        pytest.param({"max_total_value": 10 * 1024**3, "max_total_unit": "GB"}, False, id="max-over-10tb-in-gb"),
        pytest.param({"max_total_value": 10240, "max_total_unit": "GB"}, True, id="max-10tb-in-gb"),
    ],
)
def test_validation(kwargs: dict[str, object], ok: bool) -> None:
    if ok:
        LoggingConfig.model_validate(kwargs)
    else:
        with pytest.raises(ValidationError):
            LoggingConfig.model_validate(kwargs)


def test_rotated_logs_within_the_keep_days_are_not_expired() -> None:
    """``app_log_keep_days`` 大于日志保留天数时, 轮转出来的旧日志按它留 (任务日志仍按保留天数删)."""
    entries = [_entry("app.log.2", 40, 20), _entry("task-1", 40, 10), _entry("app.log.1", 40, 9)]
    limits = partial(plan, entries, 200, retention_days=7, keep_below=10, max_total=1000, now=NOW)
    assert [e.path.name for e in limits()] == ["app.log.2", "task-1", "app.log.1"]
    assert [e.path.name for e in limits(app_keep_days=30)] == ["task-1"]


def test_a_round_says_which_files_went_and_why(tmp_path: Path) -> None:
    """清理日志自身记一行: 删了哪些、多大、按哪条规则 (Q489)."""
    _tree(tmp_path)
    outcome = log_retention.apply(tmp_path, _settings(max_total_kb=30), active_task_ids={2}, now=NOW)
    assert any(line.startswith(f"app.log.1 {5 * KB}B ") and line.endswith(" expired") for line in outcome.details)
    assert any(line.startswith("request.log.2 ") and line.endswith(" over_max_total") for line in outcome.details)
    assert not any(line.startswith("task-") for line in outcome.details)
