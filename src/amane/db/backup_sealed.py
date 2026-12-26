"""(fork) 用户对封存备份、找不到的备份做的几件事: 列出来、看里面独有什么、移走选中的、说「知道了 / 不用再找」.

程序自己从不移走或删除封存的备份; 这里的移走只在用户看过独有内容、点了之后做, 进回收文件夹, 7 天后真删.
「不用再找」只是不再提醒: 指纹记着, 文件再出现时重新钉上 / 封存 (见 ``backup_retention._follow``).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import sqlite3
from collections.abc import Collection, Generator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
    _record_moves,
    _regular,
    _seal_all,
    _seal_targets,
    backup_stamp,
)
from .backup_seal import marker_path, print_data, print_of, write_marker
from .backup_state import PinMark, State, pin_data, pin_marker_path, save_state, sync_pin_markers, write_pin_marker

logger = structlog.get_logger()

_SIDE = ("-wal", "-shm", ".json", ".ids.gz")
_SAMPLES = 10
_DISK_FULL_WINERRORS = (39, 112)
"""``ERROR_HANDLE_DISK_FULL`` / ``ERROR_DISK_FULL``."""


@contextlib.contextmanager
def writing() -> Generator[None]:
    """写记录、移文件时的系统错误换成代号: ``disk_full`` 或 ``write_failed``."""
    try:
        yield
    except OSError as exc:
        logger.warning("backup operation could not write", error=str(exc))
        full = exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in _DISK_FULL_WINERRORS
        raise ConfirmError("disk_full" if full else "write_failed") from exc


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
    """一份备份里有、同一个库别的备份 (回收文件夹里的、一起选中的不算) 没有的."""

    name: str
    checked: bool
    """影片等条目比过了; 否则只能说核不出来."""
    entries: list[OnlyEntries] = field(default_factory=list)
    more_rows: list[MoreRows] = field(default_factory=list)
    basis: str = ""
    """上面的结论和作证的那几份算出的值: 移走时带回来重算, 不一样就要重新看."""


def _basis_of(result: Unique, only: Mapping[str, list[str]], witnesses: Sequence[tuple[str, int, int]]) -> str:
    body = [
        result.name,
        result.checked,
        only,
        [(m.table, m.rows, m.others) for m in result.more_rows],
        sorted(witnesses),
    ]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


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


def _find(data_dir: Path, view: _Preview, seen: Sequence[tuple[str, int]], now: datetime) -> list[SealedItem]:
    """页面上看到的那几份 ``(名字, 大小)``; 有一份对不上就整批不做."""
    listed = {i.name: i for i in _sealed_in(data_dir, view, now)}
    items: list[SealedItem] = []
    for name, size in dict.fromkeys(seen):
        item = listed.get(name)
        if item is None or item.size != size:
            raise ConfirmError("changed")
        items.append(item)
    return items


def _entries_of(backup: Path) -> Entries | None:
    entries = load_entries(backup)
    if entries is None:
        try:
            entries = read_entries(backup)
        except OSError, sqlite3.Error:
            return None
    return entries


def unique_contents(data_dir: Path, seen: Sequence[tuple[str, int]], *, now: datetime | None = None) -> list[Unique]:
    """每一份里有、**没被选中的**备份里没有的: 一起移走时, 只在选中的几份之间有的也要列出来."""
    now = now or datetime.now(UTC)
    view = _preview(data_dir, now)
    items = _find(data_dir, view, seen, now)
    chosen = {item.name for item in items}
    return [_unique_of(data_dir, view, item, chosen) for item in items]


def _unique_of(data_dir: Path, view: _Preview, item: SealedItem, chosen: Collection[str]) -> Unique:
    path = data_dir / item.name
    mine = check_backup(path, with_digest=False)
    if mine.state is not CheckState.OK:
        result = Unique(item.name, checked=False)
        result.basis = _basis_of(result, {}, [])
        return result

    def usable(found: _Found) -> bool:
        return found.item.db == item.database and found.rel not in chosen

    rows: dict[str, int] = {}
    others: list[Path] = []
    witnesses: list[tuple[str, int, int]] = []
    for found in filter(usable, view.found):
        check = view.checks[found.item.path] or check_backup(found.item.path, with_digest=False)
        if check.state is not CheckState.OK:
            continue
        others.append(found.item.path)
        if (st := _regular(found.item.path)) is not None:
            witnesses.append((found.rel, st.st_size, st.st_mtime_ns))
        for table, count in check.rows.items():
            rows[table] = max(rows.get(table, 0), count)
    result = Unique(item.name, checked=False)
    result.more_rows = [
        MoreRows(table, count, rows.get(table, 0))
        for table, count in sorted(mine.rows.items())
        if "#" not in table and count > rows.get(table, 0)
    ]
    own = _entries_of(path) if item.database == _MAIN_DB else None
    if own is None:
        result.basis = _basis_of(result, {}, witnesses)
        return result
    # 读不出清单的那份当它什么都没有: 只会多列
    rest = [_entries_of(other) or {} for other in others]
    result.checked = True
    held: dict[str, list[str]] = {}
    for table in ENTRY_TABLES:
        only = sorted(own.get(table, {}).keys() - set().union(*(e.get(table, {}).keys() for e in rest)))
        if only:
            held[table] = only
            result.entries.append(OnlyEntries(table, len(only), [own[table][k] for k in only[:_SAMPLES]]))
    result.basis = _basis_of(result, held, witnesses)
    return result


def remove_sealed(
    data_dir: Path, seen: Sequence[tuple[str, int]], basis: Mapping[str, str], *, now: datetime | None = None
) -> None:
    """用户移走选中的封存备份: 改名进回收文件夹 (连同旁文件), 7 天后真删. ``basis`` 是看独有内容时每份的那个值,
    重算对不上 (作证的备份也移走了、内容变了) 就整批不做."""
    now = now or datetime.now(UTC)
    if not _APPLY_LOCK.acquire(blocking=False):
        raise ConfirmError("busy")
    try:
        view = _preview(data_dir, now)
        if view.state.damaged:  # 记录还没补好: 等下一次清理
            raise ConfirmError("busy")
        items = _find(data_dir, view, seen, now)
        chosen = {item.name for item in items}
        if any(_unique_of(data_dir, view, item, chosen).basis != basis.get(item.name) for item in items):
            raise ConfirmError("changed")
        for item in items:
            try:
                with writing():
                    _remove_one(data_dir, view.state, item, now)
            except ConfirmError as exc:
                exc.moved = sum(not (data_dir / other.name).exists() for other in items)
                raise
    finally:
        _APPLY_LOCK.release()


def _remove_one(data_dir: Path, state: State, item: SealedItem, now: datetime) -> None:
    """能因为磁盘满而失败的写入都在移动之前: 失败时文件还在原处."""
    root = data_dir / BACKUP_DIRNAME
    name = item.name
    source = data_dir / name
    old = source.parents[len(Path(name).parts) - 4] if item.in_trash else None
    original = source.relative_to(old).as_posix() if old is not None else name
    folder = backup_trash.new_folder(root, now)
    try:
        write_atomic(folder / backup_trash.RELEASED_FILE, b"")
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        _append_log(
            data_dir,
            {"event": "released", "time": stamp, "file": name, "moved_to": folder.relative_to(data_dir).as_posix()},
        )
        state.sealed[name] = replace(state.sealed[name], released=True)
        state.pins.pop(name, None)
        state.prints.pop(name, None)
        state.dismissed.pop(name, None)
        save_state(root, state)
        backup_trash.move_in(data_dir, folder, original, source)
    except OSError:
        for leftover in (folder / backup_trash.RELEASED_FILE, folder / f"{backup_trash.RELEASED_FILE}.tmp"):
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)
        backup_trash.remove_empty(folder)
        raise
    for suffix in _SIDE:
        side = source.with_name(source.name + suffix)
        if _regular(side) is not None:
            backup_trash.move_in(data_dir, folder, original + suffix, side)
    marker_path(source).unlink(missing_ok=True)
    pin_marker_path(source).unlink(missing_ok=True)
    if old is not None:
        backup_trash.remove_empty(old)


def dismiss(data_dir: Path, name: str | None, *, now: datetime | None = None) -> None:
    """``name`` 为 ``None``: 封存提示知道了. 否则: 找不到的那份不用再找, 它的库恢复清理."""
    _dismiss(data_dir, [] if name is None else [name], now, sealed_only=False)


def dismiss_missing(data_dir: Path, names: Sequence[str], *, now: datetime | None = None) -> None:
    """页面上列出的找不到的封存备份一起不用再找; 有一份对不上就整批不做. 钉住的不在其中, 要单独点."""
    if not names:
        raise ConfirmError("changed")
    _dismiss(data_dir, list(dict.fromkeys(names)), now, sealed_only=True)


def _dismiss(data_dir: Path, names: list[str], now: datetime | None, *, sealed_only: bool) -> None:
    now = now or datetime.now(UTC)
    if not _APPLY_LOCK.acquire(blocking=False):
        raise ConfirmError("busy")
    try:
        state, _ = _load(data_dir)
        if state.damaged:
            raise ConfirmError("busy")
        with writing():
            if not names:
                state.notice = False
                save_state(data_dir / BACKUP_DIRNAME, state)
                return
            view = _preview(data_dir, now)
            followed = _follow(data_dir, view.found, view.checks, view.state)
            missing = set(followed.missing_sealed)
            if not sealed_only:
                missing |= set(followed.missing_pins)
            if not missing.issuperset(names):
                raise ConfirmError("changed")
            for name in names:
                _give_up(data_dir, view.state, name)
            _record_moves(data_dir, followed, view.state)
            save_state(data_dir / BACKUP_DIRNAME, view.state)
            sync_pin_markers(data_dir, view.state)
    finally:
        _APPLY_LOCK.release()


def _give_up(data_dir: Path, state: State, name: str) -> None:
    """改 ``state``: 不再找 ``name`` 那一份. 原来那份的指纹记着, 它再出现时重新钉上 / 封存."""
    path = data_dir / name
    pin = state.pins.get(name)
    seal = state.sealed.get(name)
    old = state.prints.get(name) or (seal.mark if seal else None)
    gone = None if pin is None else PinMark(pin, old, released=True)
    mark = print_of(path)
    if mark is not None:  # 原处换了内容: 不找原来那份, 现在这份照样钉着 / 封着
        if pin is not None:
            state.prints[name] = mark
            if gone is not None and old is not None:
                state.dismissed[name] = gone
        if seal is not None:
            state.sealed[name] = replace(seal, mark=mark)
        return
    record: dict[str, Any] = {
        "event": "dismissed",
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "file": name,
    }
    # 两种标记都先改: 改不成就整件事不做. 标记留着, 旧拷贝覆盖回来后靠它认出这份要钉住、封存
    if pin is not None and gone is not None:
        state.dismissed[name] = gone
        write_pin_marker(path, gone)
        record |= pin_data(pin) | ({"print": print_data(old)} if old else {})
    if seal is not None:
        mark = seal.mark if seal.mark is not None and seal.mark.sha256 else old or seal.mark
        state.sealed[name] = replace(seal, mark=mark, released=True)
        if path.parent.is_dir():
            write_marker(path, state.sealed[name])
    state.pins.pop(name, None)
    state.prints.pop(name, None)
    _append_log(data_dir, record)
