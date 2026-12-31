"""测试模式撤回: 把账本里的文件操作逐条倒回去, 以及「保留改动」时清空存放处.

撤回绝不覆盖或删除用户的东西:

- 只删指纹与 amane 当时写出的一致的产物; 被改过则跳过并报告.
- 目标位置被占用时跳过并报告, 原文件仍留在存放处.
- 逐条独立, 单条异常不影响其余.

本模块只管文件系统条目; ``MEDIA_PATH`` (数据库行) 由 ``handlers/test_mode.py`` 处理.
所有磁盘操作都不记账 (不经 ``fsops``); 但成果清单 (``outputs.py``) 要和磁盘一致: 每条撤回成功 (``UNDONE``) 后, 对它碰过的路径追加
``undone`` 行 (``journal_seq`` 是账本序号).
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import structlog

from . import outputs
from .fsops import prune_undo_dirs, raw_move, rmtree_nofollow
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


def _undo_create(entry: JournalEntry, original_at: str | None = None) -> UndoOutcome:
    assert entry.path is not None
    path = Path(entry.path)
    current = fingerprint_of(path)
    if current is None:
        return UndoOutcome(UndoStatus.NOOP)
    if original_at is not None and not os.path.lexists(original_at):
        # 倒序撤回到这里时更晚的条目都已处理完, 原件理应已回到 original_at. 仍不在, 说明它被清掉了, 或因更晚的条目
        # 没能倒回 (被跳过、上次撤回中断) 而仍在 path 上: 此时删 path 可能删掉原件.
        return UndoOutcome(
            UndoStatus.SKIPPED, f"此前被换下的原文件已不在 {original_at}, 为免两份都丢失未删除新文件: {path}"
        )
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
    prune_undo_dirs(stored.parent, undo_root)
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


def plan_undo(entries: list[JournalEntry]) -> dict[int, str]:
    """CREATE 的 seq → 同一路径上紧挨在它之前的 PRESERVE / MOVE 把原件挪去的位置, 交给 ``undo_fs_entry``.

    按整张账本 (含已撤回标记的条目) 配对, 但这里不看磁盘: 原件此刻可能正被更晚的条目 (备份还原、回收站还原、
    删除回收目录等) 挪在别处, 要等倒序撤回到这条 CREATE、更晚的条目都已倒回之后, 才能判断原件还在不在
    (见 ``_undo_create``).
    """
    original_at: dict[int, str] = {}
    last_on_path: dict[str, JournalEntry] = {}
    for entry in sorted((e for e in entries if e.effective), key=lambda e: e.seq):
        if entry.op not in (JournalOp.CREATE, JournalOp.PRESERVE, JournalOp.MOVE) or entry.path is None:
            continue
        key = os.path.normcase(entry.path)
        earlier = last_on_path.get(key)
        if (
            entry.op is JournalOp.CREATE
            and earlier is not None
            and earlier.op is not JournalOp.CREATE
            and earlier.done
            and earlier.dest is not None
        ):
            original_at[entry.seq] = earlier.dest
        last_on_path[key] = entry
    return original_at


def _touched_paths(entry: JournalEntry) -> list[str]:
    """撤回这条账本条目时磁盘上被动过的路径 (成果清单要给它们记 ``undone``)."""
    match entry.op:
        case JournalOp.MOVE:
            return [p for p in (entry.dest, entry.path) if p]
        case JournalOp.CREATE | JournalOp.PRESERVE:
            return [entry.path] if entry.path else []
        case _:
            return []


def undo_fs_entry(entry: JournalEntry, original_at: str | None = None) -> UndoOutcome:
    """撤回一条文件系统条目; 任何异常都折成 FAILED, 不外抛. ``original_at`` 来自 ``plan_undo``, 须按倒序逐条调用.

    撤回成功后在成果清单里给碰过的路径追加 ``undone`` 行 (记清单失败只记日志, 不改变撤回结果).
    """
    outcome = _undo_fs_entry(entry, original_at)
    if outcome.status is UndoStatus.UNDONE:
        for path in _touched_paths(entry):
            outputs.record_undone(path, journal_seq=entry.seq)
    return outcome


def _undo_fs_entry(entry: JournalEntry, original_at: str | None) -> UndoOutcome:
    if entry.done and not entry.ok:
        return UndoOutcome(UndoStatus.NOOP)
    try:
        match entry.op:
            case JournalOp.MOVE:
                return _undo_move(entry)
            case JournalOp.CREATE:
                return _undo_create(entry, original_at)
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


_SLOT_NAME = re.compile(r"^\d+-[0-9a-f]{8}$")
"""存放目录名: ``fsops.undo_store`` 的 ``{seq}-{8 位十六进制}``; 不符合的名字不当作存放目录删除."""


def _store_slot(entry: JournalEntry) -> Path | None:
    """PRESERVE 条目在存放处里独占的那一级目录; 位置异常 (不在存放处内或名字不是存放目录名) 返回 None."""
    if entry.op is not JournalOp.PRESERVE or not entry.undo_root or not entry.dest:
        return None
    root = Path(entry.undo_root)
    try:
        parts = Path(entry.dest).relative_to(root).parts
    except ValueError:
        return None
    if not parts or root.name != UNDO_DIRNAME or not _SLOT_NAME.fullmatch(parts[0]):
        return None
    return root / parts[0]


_REPARSE_POINT = 0x400
"""Windows ``FILE_ATTRIBUTE_REPARSE_POINT``: 符号链接、junction、挂载点等."""


def _is_reparse(path: Path) -> bool:
    """符号链接或任何重解析点 (Windows 的 junction 的 ``is_symlink()`` 为假); 不存在返回 False."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return path.is_symlink() or path.is_junction() or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _real_parent(path: Path) -> str:
    return os.path.normcase(str(Path(os.path.realpath(path)).parent))


def _real(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _plain_dir(path: Path) -> bool:
    """是真正的目录: 不是重解析点."""
    return not _is_reparse(path) and path.is_dir()


def _slot_dir_ok(path: Path) -> bool:
    """``path`` 是 ``.amane_undo`` 下名字符合存放目录命名的真目录, 且真实位置确实就在该存放处根目录下."""
    parent = path.parent
    return (
        parent.name == UNDO_DIRNAME
        and _SLOT_NAME.fullmatch(path.name) is not None
        and _plain_dir(parent)
        and _plain_dir(path)
        and _real_parent(path) == _real(parent)
    )


def commit_journal(journal: ChangeJournal, through_seq: int | None = None) -> CommitResult:
    """保留改动: 先原子地清掉账本里已读到的条目, 再永久删除它们的存放目录.

    顺序保证不会出现「账本还在、原件已没」: 清账本失败 (抛 ``OSError``) 时存放处原样不动; 删存放目录失败只留下
    孤儿目录并写进结果. 读取之后才追加的条目与它们的存放目录不受影响.
    """
    # (fork) 给了 ``through_seq`` 时只清到这一条 (用户看到的最后一条): 之后记的账与存放目录原样留着.
    entries = [e for e in journal.entries() if through_seq is None or e.seq <= through_seq]
    if not entries:
        return CommitResult()
    max_seq = max(e.seq for e in entries)
    roots = undo_roots(entries)
    for root in roots:
        if os.path.lexists(root) and not _plain_dir(root):
            raise OSError(f"存放处不是目录 (或是符号链接 / junction): {root}")
    slots: dict[str, Path] = {}
    for entry in entries:
        slot = _store_slot(entry)
        if slot is not None:
            slots[os.path.normcase(str(slot))] = slot
    journal.retain(lambda current: [e for e in current if e.seq > max_seq])
    result = CommitResult()
    for slot in slots.values():
        if not os.path.lexists(slot):
            continue
        if not _plain_dir(slot) or _real_parent(slot) != _real(slot.parent):
            result.orphans.append(str(slot))
            continue
        try:
            rmtree_nofollow(slot)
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


@dataclass(frozen=True)
class Residue:
    path: Path
    bytes: int


def _dir_bytes(path: Path) -> int:
    return undo_storage_bytes([path])


def _recorded_names(entries: list[JournalEntry]) -> set[str]:
    """账本记过的存放目录名. ``{seq}-{8 位十六进制}`` 全局唯一, 按名字比对, 不受库路径写法 (映射盘 / UNC / 别名) 影响.

    账本里任一 ``dest`` 的上级目录名也算记过, 存放位置的哪一级是存放目录不必再猜.
    """
    names: set[str] = set()
    for entry in entries:
        if (slot := _store_slot(entry)) is not None:
            names.add(slot.name)
        if entry.dest:
            names.update(parent.name for parent in Path(entry.dest).parents)
    return names


def find_residues(library_roots: list[Path], entries: list[JournalEntry]) -> list[Residue]:
    """各库根 (以及账本里出现过的存放处) 的 ``.amane_undo`` 下账本没记的存放目录.

    ``entries`` 传账本的全部条目 (含明确失败的: 它们留下的空存放目录仍是账本记过的).
    清空记录后账本不再记得它们, 扫描与清理面板又都跳过 ``.amane_undo``, 所以单独列出.
    只认名字符合存放目录命名的真目录; 符号链接、junction 等重解析点一概不算, 存放处根目录本身也是.
    """
    recorded = _recorded_names(entries)
    roots: dict[str, Path] = {}
    for library_root in library_roots:
        root = library_root / UNDO_DIRNAME
        if os.path.lexists(root) and _real_parent(root) == _real(library_root):
            roots.setdefault(_real(root), root)
    for root in undo_roots(entries):
        roots.setdefault(_real(root), root)  # 同一目录的不同写法只扫一次
    found: list[Residue] = []
    for root in roots.values():
        if not _plain_dir(root):
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name in recorded or not _slot_dir_ok(child):
                continue
            found.append(Residue(child, _dir_bytes(child)))
    return found


@dataclass
class ClearResiduesResult:
    removed: int = 0
    failed: list[str] = field(default_factory=list)


def clear_residues(residues: list[Residue]) -> ClearResiduesResult:
    """永久删除 ``find_residues`` 找到的目录; 只删 ``.amane_undo`` 下名字符合存放目录命名的真目录, 拒绝符号链接与
    junction (含 ``.amane_undo`` 本身), 逐个独立."""
    result = ClearResiduesResult()
    for residue in residues:
        path = residue.path
        if not _slot_dir_ok(path):
            result.failed.append(str(path))
            continue
        try:
            rmtree_nofollow(path)
        except OSError as exc:
            logger.warning("residue removal failed", path=str(path), error=str(exc))
            result.failed.append(str(path))
            continue
        result.removed += 1
        with contextlib.suppress(OSError):
            path.parent.rmdir()
    return result
