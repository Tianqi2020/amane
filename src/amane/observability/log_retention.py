"""日志保留: 按设置 (``logging.retention_days`` / ``keep_below_*`` / ``max_total_*``) 清理日志目录.

用户 2026-12 定的规则:

1. 日志总量不超过「这个量以内全部保留」(``keep_below``) 时一律不删, 不管多旧;
2. 超过它时, 删掉早于 ``retention_days`` 天的条目 (最旧的先删), 删到不超过 ``keep_below`` 或没有过期条目为止;
3. 仍超过总量上限 (``max_total``) 时, 不管天数, 从最旧的开始删, 删到不超过上限.

能删的条目: 已结束任务的日志目录 (``tasks/task-{id}``, 排队中与执行中的不动)、轮转出去的 ``app.log.N`` / ``request.log.N``,
以及旧启动器每次启动挪进 ``archive/`` 的整批日志 (``archive/<YYYYMMDD-HHMMSS>``, 以后不再产生). 只认这种启动器的名字格式:
``archive/`` 下其它名字的东西 (比如日志目录被指到公用目录、里面恰好有个 ``archive`` 文件夹) 与 ``tasks/`` 下不认识的
东西、其它不认识的文件一样, 只计入总量、不进可删条目、不删. 正在写的 ``app.log`` / ``request.log``
不删, 但计入总量. (fork) 任务共用的设置副本目录 ``tasks/config`` 不是任务目录, 同样只计总量, 由 ``shared_config.py`` 清理. 修改时间在最近 ``RECENT_GUARD_SECONDS`` (10 分钟) 内的条目一律跳过不删 (只计总量): 活动任务列表是扫描前的
快照, 之后才开始的任务不受它保护, 这条兜底防止删到正在写的目录. 条目的新旧按其中最新文件的修改时间. 删除失败的条目跳过, 下一轮再试.

由 ``app/trash_janitor.py`` 的定时循环调用 (启动后稍等, 之后每 6 小时一次).
"""

from __future__ import annotations

import os
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..config.manager import LoggingConfig

logger = structlog.get_logger()

TASKS_DIRNAME = "tasks"
ARCHIVE_DIRNAME = "archive"
_TASK_DIR = re.compile(r"task-(\d+)")
_ROTATED_LOG = re.compile(r"(app|request)\.log\.\d+")
RECENT_GUARD_SECONDS = 600
"""修改时间距现在不足这么久的条目不删 (可能是活动任务列表快照之后才开始写的)."""
_LAUNCHER_ARCHIVE = re.compile(r"\d{8}-\d{6}")
_ACTIVE_LOGS = frozenset({"app.log", "request.log"})


@dataclass(frozen=True)
class LogEntry:
    path: Path
    size: int
    newest: float
    """其中最新文件的修改时间 (epoch 秒)."""


@dataclass
class RetentionOutcome:
    total_before: int = 0
    total_after: int = 0
    removed: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    failed: list[Path] = field(default_factory=list)
    """(fork) 删失败的条目: 可能已经删掉一部分."""
    details: list[str] = field(default_factory=list)
    """(fork) 删掉的日志文件与归档逐个记 (名字、大小、多旧、按哪条规则); 任务目录只记个数与字节."""


def task_ids_of(paths: Collection[Path]) -> list[int]:
    """(fork) 其中任务日志目录 (``task-{id}``) 的任务号."""
    return [int(match.group(1)) for path in paths if (match := _TASK_DIR.fullmatch(path.name))]


def _usage(path: Path) -> tuple[int, float]:
    """(字节数, 最新修改时间); 目录递归, 链接不跟随. 读不到的文件跳过."""
    if path.is_symlink() or not path.is_dir():
        try:
            st = path.lstat()
        except OSError:
            return 0, 0.0
        return st.st_size, st.st_mtime
    size = 0
    newest = 0.0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                st = (Path(root) / name).lstat()
            except OSError:
                continue
            size += st.st_size
            newest = max(newest, st.st_mtime)
    if newest == 0.0:
        try:
            newest = path.stat().st_mtime
        except OSError:
            newest = 0.0
    return size, newest


def _children(directory: Path) -> list[Path]:
    try:
        with os.scandir(directory) as entries:
            return sorted(Path(entry.path) for entry in entries)
    except OSError:
        return []


def collect(log_dir: Path, active_task_ids: Collection[int]) -> tuple[list[LogEntry], int]:
    """能删的条目, 以及日志目录的总量 (含不能删的当前日志与活动任务的日志)."""
    entries: list[LogEntry] = []
    total = 0
    for path in _children(log_dir):
        name = path.name
        if name == TASKS_DIRNAME and path.is_dir():
            for task_dir in _children(path):
                size, newest = _usage(task_dir)
                total += size
                match = _TASK_DIR.fullmatch(task_dir.name)
                if match is not None and int(match.group(1)) not in active_task_ids:
                    entries.append(LogEntry(task_dir, size, newest))
        elif name == ARCHIVE_DIRNAME and path.is_dir():
            for batch in _children(path):
                size, newest = _usage(batch)
                total += size
                if _LAUNCHER_ARCHIVE.fullmatch(batch.name) and batch.is_dir() and not batch.is_symlink():
                    entries.append(LogEntry(batch, size, newest))
        else:
            size, newest = _usage(path)
            total += size
            if _ROTATED_LOG.fullmatch(name):
                entries.append(LogEntry(path, size, newest))
    return entries, total


def plan(
    entries: list[LogEntry],
    total: int,
    *,
    retention_days: int,
    keep_below: int,
    max_total: int,
    now: datetime | None = None,
    app_keep_days: int = 0,
) -> list[LogEntry]:
    """按上面的三条规则选出要删的条目 (最旧的在前). 纯计算, 不碰文件.

    (fork) ``app_keep_days``: 这么多天以内的轮转日志不按第 2 条删 (第 3 条的总量上限仍然有效)."""
    if total <= keep_below:
        return []
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=retention_days)).timestamp()
    app_cutoff = ((now or datetime.now(UTC)) - timedelta(days=app_keep_days)).timestamp()
    ordered = sorted(entries, key=lambda e: (e.newest, str(e.path)))
    chosen: list[LogEntry] = []
    chosen_ids: set[int] = set()
    remaining = total
    for entry in ordered:
        if remaining <= keep_below or entry.newest >= cutoff:
            break
        if app_keep_days and entry.newest >= app_cutoff and _ROTATED_LOG.fullmatch(entry.path.name):
            continue
        chosen.append(entry)
        chosen_ids.add(id(entry))
        remaining -= entry.size
    for entry in ordered:
        if remaining <= max_total:
            break
        if id(entry) in chosen_ids:
            continue
        chosen.append(entry)
        remaining -= entry.size
    return chosen


def _remove(path: Path, log_dir: Path) -> None:
    resolved_root = log_dir.resolve()
    if path.name in _ACTIVE_LOGS or resolved_root not in path.resolve().parents:
        raise OSError(f"不在可清理的范围内: {path}")
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def apply(
    log_dir: Path, settings: LoggingConfig, active_task_ids: Collection[int], *, now: datetime | None = None
) -> RetentionOutcome:
    """清理一轮 (同步, 调用方放进线程)."""
    entries, total = collect(log_dir, active_task_ids)
    guard = ((now or datetime.now(UTC)) - timedelta(seconds=RECENT_GUARD_SECONDS)).timestamp()
    entries = [entry for entry in entries if entry.newest < guard]
    outcome = RetentionOutcome(total_before=total, total_after=total)
    moment = now or datetime.now(UTC)
    expired = (moment - timedelta(days=settings.retention_days)).timestamp()
    task_count = task_bytes = 0
    for entry in plan(
        entries,
        total,
        retention_days=settings.retention_days,
        keep_below=settings.keep_below_bytes,
        max_total=settings.max_total_bytes,
        now=now,
        app_keep_days=settings.app_log_keep_days,
    ):
        try:
            _remove(entry.path, log_dir)
        except OSError as exc:
            outcome.errors.append(f"{entry.path.name}: {exc}")
            outcome.failed.append(entry.path)
            continue
        outcome.removed.append(entry.path)
        outcome.total_after -= entry.size
        if _TASK_DIR.fullmatch(entry.path.name):
            task_count, task_bytes = task_count + 1, task_bytes + entry.size
        else:
            rule = "expired" if entry.newest < expired else "over_max_total"
            age = (moment.timestamp() - entry.newest) / 86400
            outcome.details.append(f"{entry.path.name} {entry.size}B {age:.1f}d {rule}")
    # 旧启动器的 archive/ 清空后把空目录也去掉, 不留空壳.
    archive = log_dir / ARCHIVE_DIRNAME
    if archive.is_dir() and not _children(archive):
        with suppress(OSError):
            archive.rmdir()
    if outcome.removed or outcome.errors:
        logger.info(
            "log retention round",
            removed=len(outcome.removed),
            total_before=outcome.total_before,
            total_after=outcome.total_after,
            files=outcome.details,
            task_dirs=task_count,
            task_bytes=task_bytes,
            retention_days=settings.retention_days,
            keep_below=settings.keep_below_bytes,
            max_total=settings.max_total_bytes,
            app_log_keep_days=settings.app_log_keep_days,
            errors=outcome.errors[:5],
        )
    return outcome
