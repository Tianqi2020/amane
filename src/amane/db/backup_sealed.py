"""(fork) 用户对封存备份、找不到的备份做的几件事: 列出来、看里面独有什么、移走一份、说「知道了 / 不用再找」.

程序自己从不移走或删除封存的备份; 这里的移走只在用户逐份点了之后做, 进回收文件夹, 7 天后真删.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import structlog

from . import backup_trash
from .backup_check import CheckState, check_backup
from .backup_entries import TABLES as ENTRY_TABLES
from .backup_entries import Entries, load_entries, read_entries
from .backup_files import write_atomic
from .backup_retention import (
    _APPLY_LOCK,
    _MAIN_DB,
    BACKUP_DIRNAME,
    ConfirmError,
    _append_log,
    _database_of,
    _files,
    _follow,
    _Found,
    _load,
    _Preview,
    _preview,
    _regular,
    _seal_all,
    _seal_targets,
    backup_stamp,
)
from .backup_seal import marker_path, print_of
from .backup_state import save_state

logger = structlog.get_logger()

_SIDE = ("-wal", "-shm", ".json", ".ids.gz")
_SAMPLES = 10


@dataclass(frozen=True)
class SealedItem:
    name: str
    """现在的相对路径."""
    database: str
    size: int
    sealed_at: datetime
    cause: tuple[str, ...]
    in_trash: bool


@dataclass(frozen=True)
class OnlyEntries:
    table: str
    count: int
    samples: list[str]


@dataclass(frozen=True)
class MoreRows:
    table: str
    rows: int
    others: int


@dataclass
class Unique:
    """一份备份里有、同一个库别的备份 (回收文件夹里的不算) 没有的."""

    checked: bool
    """影片等条目比过了; 否则只能说核不出来."""
    entries: list[OnlyEntries] = field(default_factory=list)
    more_rows: list[MoreRows] = field(default_factory=list)


def _size_of(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        st = _regular(path.with_name(path.name + suffix))
        total += st.st_size if st is not None else 0
    return total


def list_sealed(data_dir: Path, *, now: datetime | None = None) -> list[SealedItem]:
    """在场的封存备份 (记录丢了还没清理过时, 按下一次清理会封存的算)."""
    now = now or datetime.now(UTC)
    view = _preview(data_dir, now)
    return _sealed_in(data_dir, view, now)


def _sealed_in(data_dir: Path, view: _Preview, now: datetime) -> list[SealedItem]:
    if view.state.seal_needed:
        _seal_all(data_dir, view.found, view.state, now)
    databases, _ = _files(data_dir)
    items: list[SealedItem] = []
    present = {f.rel for f in view.found}
    for rel in _seal_targets(data_dir, view.found):
        seal = view.state.sealed.get(rel)
        if seal is None:
            continue
        items.append(
            SealedItem(
                name=rel,
                database=_database_of(Path(rel).name, databases) or "",
                size=_size_of(data_dir / rel),
                sealed_at=seal.at,
                cause=seal.cause,
                in_trash=rel not in present,
            )
        )
    return sorted(items, key=lambda i: (i.database, -(backup_stamp(Path(i.name).name) or i.sealed_at).timestamp()))


def _find(data_dir: Path, view: _Preview, name: str, size: int, now: datetime) -> SealedItem:
    item = next((i for i in _sealed_in(data_dir, view, now) if i.name == name), None)
    if item is None or item.size != size:
        raise ConfirmError("changed")
    return item


def _entries_of(backup: Path) -> Entries | None:
    entries = load_entries(backup)
    if entries is None:
        try:
            entries = read_entries(backup)
        except OSError, sqlite3.Error:
            return None
    return entries


def unique_contents(data_dir: Path, name: str, size: int, *, now: datetime | None = None) -> Unique:
    now = now or datetime.now(UTC)
    view = _preview(data_dir, now)
    item = _find(data_dir, view, name, size, now)
    path = data_dir / name
    mine = check_backup(path, with_digest=False)
    if mine.state is not CheckState.OK:
        return Unique(checked=False)

    def usable(found: _Found) -> bool:
        return found.item.db == item.database and found.rel != name

    rows: dict[str, int] = {}
    others: list[Path] = []
    for found in filter(usable, view.found):
        check = view.checks[found.item.path] or check_backup(found.item.path, with_digest=False)
        if check.state is not CheckState.OK:
            continue
        others.append(found.item.path)
        for table, count in check.rows.items():
            rows[table] = max(rows.get(table, 0), count)
    result = Unique(checked=False)
    result.more_rows = [
        MoreRows(table, count, rows.get(table, 0))
        for table, count in sorted(mine.rows.items())
        if "#" not in table and count > rows.get(table, 0)
    ]
    own = _entries_of(path) if item.database == _MAIN_DB else None
    if own is None:
        return result
    # 读不出清单的那份当它什么都没有: 只会多列
    rest = [_entries_of(other) or {} for other in others]
    result.checked = True
    for table in ENTRY_TABLES:
        only = sorted(own.get(table, {}).keys() - set().union(*(e.get(table, {}).keys() for e in rest)))
        if only:
            result.entries.append(OnlyEntries(table, len(only), [own[table][k] for k in only[:_SAMPLES]]))
    return result


def remove_sealed(data_dir: Path, name: str, size: int, *, now: datetime | None = None) -> None:
    """用户移走一份封存的备份: 改名进回收文件夹 (连同旁文件), 7 天后真删."""
    now = now or datetime.now(UTC)
    if not _APPLY_LOCK.acquire(blocking=False):
        raise ConfirmError("busy")
    try:
        view = _preview(data_dir, now)
        if view.state.damaged:  # 记录还没补好: 等下一次清理
            raise ConfirmError("busy")
        item = _find(data_dir, view, name, size, now)
        root = data_dir / BACKUP_DIRNAME
        source = data_dir / name
        old = source.parents[len(Path(name).parts) - 4] if item.in_trash else None
        original = source.relative_to(old).as_posix() if old is not None else name
        folder = backup_trash.new_folder(root, now)
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        _append_log(
            data_dir,
            {"event": "released", "time": stamp, "file": name, "moved_to": folder.relative_to(data_dir).as_posix()},
        )
        backup_trash.move_in(data_dir, folder, original, source)
        write_atomic(folder / backup_trash.RELEASED_FILE, b"")
        for suffix in _SIDE:
            side = source.with_name(source.name + suffix)
            if _regular(side) is not None:
                backup_trash.move_in(data_dir, folder, original + suffix, side)
        marker_path(source).unlink(missing_ok=True)
        if old is not None:
            backup_trash.remove_empty(old)
        view.state.sealed[name] = replace(view.state.sealed[name], released=True)
        view.state.pins.pop(name, None)
        view.state.prints.pop(name, None)
        save_state(root, view.state)
    finally:
        _APPLY_LOCK.release()


def dismiss(data_dir: Path, name: str | None, *, now: datetime | None = None) -> None:
    """``name`` 为 ``None``: 封存提示知道了. 否则: 找不到的那份不用再找, 它的库恢复清理."""
    now = now or datetime.now(UTC)
    if not _APPLY_LOCK.acquire(blocking=False):
        raise ConfirmError("busy")
    try:
        state, _ = _load(data_dir)
        if state.damaged:
            raise ConfirmError("busy")
        if name is None:
            state.notice = False
        else:
            view = _preview(data_dir, now)
            followed = _follow(data_dir, view.found, view.checks, view.state)
            if name not in followed.missing_pins and name not in followed.missing_sealed:
                raise ConfirmError("changed")
            state = view.state
            path = data_dir / name
            mark = print_of(path)
            if mark is not None:  # 原处换了内容: 不找原来那份, 现在这份照样钉着 / 封着
                if name in state.pins:
                    state.prints[name] = mark
                if seal := state.sealed.get(name):
                    state.sealed[name] = replace(seal, mark=mark)
            else:
                state.pins.pop(name, None)
                state.prints.pop(name, None)
                if seal := state.sealed.get(name):
                    state.sealed[name] = replace(seal, released=True)
                marker_path(path).unlink(missing_ok=True)
                stamp = datetime.now(UTC).isoformat(timespec="seconds")
                _append_log(data_dir, {"event": "dismissed", "time": stamp, "file": name})
        save_state(data_dir / BACKUP_DIRNAME, state)
    finally:
        _APPLY_LOCK.release()
