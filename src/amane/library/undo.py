"""测试模式撤回: 把账本里的文件操作逐条倒回去, 以及「保留改动」时清空存放处.

撤回绝不覆盖或删除用户的东西:

- 只删指纹与 amane 当时写出的一致的产物; 被改过则跳过并报告.
- 目标位置被占用时跳过并报告, 原文件仍留在存放处.
- 逐条独立, 单条异常不影响其余.

本模块只管文件系统条目; ``MEDIA_PATH`` (数据库行) 由 ``handlers/test_mode.py`` 处理.
所有磁盘操作都不记账 (不经 ``fsops``).
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import structlog

from .fsops import raw_move
from .journal import ChangeJournal, Fingerprint, JournalEntry, JournalOp, fingerprint_of
from .rules import UNDO_DIRNAME

logger = structlog.get_logger()


class UndoStatus(StrEnum):
    UNDONE = "undone"
    NOOP = "noop"
    """磁盘上已经是撤回后的样子, 或该操作根本没有发生."""
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class UndoOutcome:
    status: UndoStatus
    reason: str | None = None


def _same_print(left: Fingerprint, right: Fingerprint) -> bool:
    return (
        left.kind == right.kind
        and left.size == right.size
        and left.mtime_ns == right.mtime_ns
        and left.target == right.target
    )


def _prune_undo_dirs(start: Path, undo_root: Path | None) -> None:
    """从存放位置的目录向上删除已空的目录, 到存放处根目录 (含) 为止."""
    if undo_root is None:
        return
    current = start
    while current.name and current != undo_root.parent:
        try:
            current.rmdir()
        except OSError:
            return
        if current.name == UNDO_DIRNAME:
            return
        current = current.parent


def _undo_move(entry: JournalEntry) -> UndoOutcome:
    assert entry.path is not None and entry.dest is not None
    source, dest = Path(entry.path), Path(entry.dest)
    dest_there = os.path.lexists(dest)
    source_there = os.path.lexists(source)
    if dest_there and not source_there:
        if entry.done and entry.fingerprint is not None:
            current = fingerprint_of(dest)
            if current is None or (entry.fingerprint.kind != "dir" and not _same_print(current, entry.fingerprint)):
                return UndoOutcome(UndoStatus.SKIPPED, f"挪动后的文件已被改动: {dest}")
        source.parent.mkdir(parents=True, exist_ok=True)
        raw_move(dest, source)
        return UndoOutcome(UndoStatus.UNDONE)
    if source_there and not dest_there:
        return UndoOutcome(UndoStatus.NOOP)
    if source_there and dest_there:
        return UndoOutcome(UndoStatus.SKIPPED, f"原位置已被占用, 文件仍在 {dest}: {source}")
    return UndoOutcome(UndoStatus.SKIPPED, f"原位置与新位置都不存在: {source}")


def _undo_create(entry: JournalEntry) -> UndoOutcome:
    assert entry.path is not None
    path = Path(entry.path)
    current = fingerprint_of(path)
    if current is None:
        return UndoOutcome(UndoStatus.NOOP)
    if entry.done:
        if entry.fingerprint is None or not _same_print(current, entry.fingerprint):
            return UndoOutcome(UndoStatus.SKIPPED, f"文件在整理后被改动过, 未删除: {path}")
    elif current.kind == "dir":
        return UndoOutcome(UndoStatus.SKIPPED, f"位置上是目录, 未删除: {path}")
    path.unlink()
    return UndoOutcome(UndoStatus.UNDONE)


def _undo_preserve(entry: JournalEntry) -> UndoOutcome:
    assert entry.path is not None and entry.dest is not None
    path, stored = Path(entry.path), Path(entry.dest)
    undo_root = Path(entry.undo_root) if entry.undo_root else None
    if not os.path.lexists(stored):
        if os.path.lexists(path):
            return UndoOutcome(UndoStatus.NOOP)
        return UndoOutcome(UndoStatus.FAILED, f"存放处的文件丢失, 无法放回: {path}")
    if os.path.lexists(path):
        return UndoOutcome(UndoStatus.SKIPPED, f"原位置已被占用, 原文件仍在 {stored}: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_move(stored, path)
    _prune_undo_dirs(stored.parent, undo_root)
    return UndoOutcome(UndoStatus.UNDONE)


def _undo_mkdir(entry: JournalEntry) -> UndoOutcome:
    assert entry.path is not None
    path = Path(entry.path)
    if not os.path.lexists(path):
        return UndoOutcome(UndoStatus.NOOP)
    if path.is_symlink() or not path.is_dir():
        return UndoOutcome(UndoStatus.SKIPPED, f"不是目录, 未删除: {path}")
    try:
        path.rmdir()
    except OSError:
        return UndoOutcome(UndoStatus.SKIPPED, f"目录非空, 未删除: {path}")
    return UndoOutcome(UndoStatus.UNDONE)


def _undo_rmdir(entry: JournalEntry) -> UndoOutcome:
    assert entry.path is not None
    path = Path(entry.path)
    if os.path.lexists(path):
        return UndoOutcome(UndoStatus.NOOP)
    path.mkdir(parents=True, exist_ok=True)
    return UndoOutcome(UndoStatus.UNDONE)


def undo_fs_entry(entry: JournalEntry) -> UndoOutcome:
    """撤回一条文件系统条目; 任何异常都折成 FAILED, 不外抛."""
    if entry.done and not entry.ok:
        return UndoOutcome(UndoStatus.NOOP)
    try:
        match entry.op:
            case JournalOp.MOVE:
                return _undo_move(entry)
            case JournalOp.CREATE:
                return _undo_create(entry)
            case JournalOp.PRESERVE:
                return _undo_preserve(entry)
            case JournalOp.MKDIR:
                return _undo_mkdir(entry)
            case JournalOp.RMDIR:
                return _undo_rmdir(entry)
            case JournalOp.MEDIA_PATH:
                raise ValueError("MEDIA_PATH 不是文件系统条目")
    except OSError as exc:
        logger.warning("undo entry failed", seq=entry.seq, op=str(entry.op), error=str(exc))
        return UndoOutcome(UndoStatus.FAILED, str(exc))


def sweep_undo_roots(entries: list[JournalEntry]) -> None:
    """撤回后删除已空的存放处根目录."""
    for root in {e.undo_root for e in entries if e.undo_root}:
        path = Path(root)
        if path.name != UNDO_DIRNAME:
            continue
        try:
            path.rmdir()
        except OSError:
            continue


def undo_roots(entries: list[JournalEntry]) -> list[Path]:
    """账本里出现过的存放处根目录 (去重, 只认名字为 ``.amane_undo`` 的目录)."""
    seen: dict[str, Path] = {}
    for entry in entries:
        if entry.undo_root:
            path = Path(entry.undo_root)
            if path.name == UNDO_DIRNAME:
                seen[os.path.normcase(str(path))] = path
    return list(seen.values())


def undo_storage_bytes(roots: list[Path]) -> int:
    total = 0
    for root in roots:
        for dirpath, _dirs, names in os.walk(root, followlinks=False):
            for name in names:
                try:
                    total += os.lstat(Path(dirpath) / name).st_size
                except OSError:
                    continue
    return total


def commit_journal(journal: ChangeJournal) -> int:
    """保留改动: 永久删除各存放处与账本. 返回删除的存放处个数; 某个存放处删不掉时抛 ``OSError`` 且账本保留."""
    entries = journal.entries()
    roots = undo_roots(entries)
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            if os.path.lexists(root):
                raise OSError(f"存放处不是目录: {root}")
            continue
        shutil.rmtree(root)
    journal.clear()
    return len(roots)
