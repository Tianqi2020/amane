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
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import structlog

from .fsops import raw_move
from .journal import ChangeJournal, JournalEntry, JournalOp, fingerprint_of, same_print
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
            if current is None or (entry.fingerprint.kind != "dir" and not same_print(current, entry.fingerprint)):
                return UndoOutcome(UndoStatus.SKIPPED, f"挪动后的文件已被改动: {dest}")
        source.parent.mkdir(parents=True, exist_ok=True)
        raw_move(dest, source)
        return UndoOutcome(UndoStatus.UNDONE)
    if source_there and not dest_there:
        return UndoOutcome(UndoStatus.NOOP)
    if source_there and dest_there:
        return UndoOutcome(UndoStatus.SKIPPED, f"原位置已被占用, 文件仍在 {dest}: {source}")
    return UndoOutcome(UndoStatus.SKIPPED, f"原位置与新位置都不存在: {source}")


def _undo_create(entry: JournalEntry, blocked: str | None = None) -> UndoOutcome:
    assert entry.path is not None
    if blocked is not None:
        return UndoOutcome(UndoStatus.SKIPPED, blocked)
    path = Path(entry.path)
    current = fingerprint_of(path)
    if current is None:
        return UndoOutcome(UndoStatus.NOOP)
    if entry.done:
        if entry.fingerprint is None or not same_print(current, entry.fingerprint):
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


def _displaced(entry: JournalEntry) -> bool:
    """较早的条目把 ``path`` 上的原件挪走 / 保全过, 而挪去的地方现在已经没有它 (已被撤回放回, 或被用户清掉)."""
    if entry.dest is None or os.path.lexists(entry.dest):
        return False
    if entry.op is JournalOp.PRESERVE:
        return entry.done
    return entry.op is JournalOp.MOVE and entry.done


def plan_undo(entries: list[JournalEntry]) -> dict[int, str]:
    """按整张账本 (含已撤回标记的条目) 预判哪些条目不能撤回 (seq → 原因), 交给 ``undo_fs_entry`` 的 ``blocked``.

    撤回是倒序的: 同一路径上先被删掉的是后建的产物, 之后才轮到更早的 PRESERVE / MOVE 把原件放回.
    若那份原件已经不在存放处, 说明它已被放回 (上次撤回中途崩溃) 或被清掉, 此时原位上的东西可能就是原件,
    删掉产物会让原件与产物都没了, 所以跳过这条 CREATE.
    """
    blocked: dict[int, str] = {}
    last_on_path: dict[str, JournalEntry] = {}
    for entry in sorted((e for e in entries if e.effective), key=lambda e: e.seq):
        if entry.op not in (JournalOp.CREATE, JournalOp.PRESERVE, JournalOp.MOVE) or entry.path is None:
            continue
        key = os.path.normcase(entry.path)
        earlier = last_on_path.get(key)
        if entry.op is JournalOp.CREATE and earlier is not None and _displaced(earlier):
            blocked[entry.seq] = f"此前被换下的原文件已不在存放处, 为免两份都丢失未删除新文件: {entry.path}"
        last_on_path[key] = entry
    return blocked


def undo_fs_entry(entry: JournalEntry, blocked: str | None = None) -> UndoOutcome:
    """撤回一条文件系统条目; 任何异常都折成 FAILED, 不外抛. ``blocked`` 来自 ``plan_undo``."""
    if entry.done and not entry.ok:
        return UndoOutcome(UndoStatus.NOOP)
    try:
        match entry.op:
            case JournalOp.MOVE:
                return _undo_move(entry)
            case JournalOp.CREATE:
                return _undo_create(entry, blocked)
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


@dataclass
class CommitResult:
    removed_stores: int = 0
    """清掉的存放目录所属的存放处个数."""
    orphans: list[str] = field(default_factory=list)
    """账本已清掉但没能删净的存放目录 (残留的孤儿, 需要人工处理)."""


def _store_slot(entry: JournalEntry) -> Path | None:
    """PRESERVE 条目在存放处里独占的那一级目录; 位置异常 (不在存放处内) 返回 None."""
    if entry.op is not JournalOp.PRESERVE or not entry.undo_root or not entry.dest:
        return None
    root = Path(entry.undo_root)
    try:
        parts = Path(entry.dest).relative_to(root).parts
    except ValueError:
        return None
    return root / parts[0] if parts and root.name == UNDO_DIRNAME else None


def commit_journal(journal: ChangeJournal) -> CommitResult:
    """保留改动: 先原子地清掉账本里已读到的条目, 再永久删除它们的存放目录.

    顺序保证不会出现「账本还在、原件已没」: 清账本失败 (抛 ``OSError``) 时存放处原样不动; 删存放目录失败只留下
    孤儿目录并写进结果. 读取之后才追加的条目与它们的存放目录不受影响.
    """
    entries = journal.entries()
    if not entries:
        return CommitResult()
    max_seq = max(e.seq for e in entries)
    roots = undo_roots(entries)
    for root in roots:
        if (root.is_symlink() or not root.is_dir()) and os.path.lexists(root):
            raise OSError(f"存放处不是目录: {root}")
    slots: dict[str, Path] = {}
    for entry in entries:
        slot = _store_slot(entry)
        if slot is not None:
            slots[os.path.normcase(str(slot))] = slot
    journal.retain(lambda current: [e for e in current if e.seq > max_seq])
    result = CommitResult()
    for slot in slots.values():
        if slot.is_symlink() or not slot.is_dir():
            if os.path.lexists(slot):
                result.orphans.append(str(slot))
            continue
        try:
            shutil.rmtree(slot)
        except OSError as exc:
            logger.warning("commit left an orphan store", path=str(slot), error=str(exc))
            result.orphans.append(str(slot))
    for root in roots:
        if not os.path.lexists(root):
            continue
        try:
            root.rmdir()
        except OSError:
            continue  # 还有别的存放目录 (之后追加的, 或孤儿)
        result.removed_stores += 1
    return result
