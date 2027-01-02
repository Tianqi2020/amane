"""(fork) 数据库备份分层保留.

认得的备份: 数据目录顶层与 ``backups/`` 下任意深度的 ``<库名>.db.<说明>.bak``, 库名是数据目录里现有的库文件;
``-wal`` / ``-shm`` 跟主文件一起计大小、一起删; 主文件已经不在的备份旁文件满一天也删. 其它文件一律不碰,
符号链接与目录联接不跟随; ``backups`` 本身是链接时整轮不做.

每个库各算各的, 满足任一层就留: 最近 ``keep_last`` 份; 最近 ``keep_days`` 个有备份的日子每天最后一份;
最近 ``keep_weeks`` 个有备份的星期 (周一起算) 每周最后一份; 日子与星期按本地时区.

相隔不到 10 分钟且内容完全相同 (SHA-256) 的几份算同一份.

清掉的先移进回收文件夹 (``backup_trash``), 满 7 天才真删; 下面说的「删」都是移走.

删除前的保险: 只有核对通过 (能打开、``PRAGMA quick_check`` 通过、里面有表) 的备份参与分层; 一个库没有任何一份通过时,
这个库一份都不删; 没通过的、检查不了的、做完不到 10 分钟的不删; 删之前先把记录写进 ``backups/cleanup-log.jsonl``
并落盘. 时间在未来或看不出来的留着, 不占名额, 不参与任何比较. 状态、清理记录、检查结果有任何一样对不上, 这一轮一份都不删
(``backup_state``; 只是 ``verified.json`` 不见了不算, 重查即可); 没有可以照着补的那种, 把在场的备份封存 (``backup_seal``): 从此不移走、不真删, 不占名额和总量,
之后新做的照常管.

内容变少的判定见 ``backup_judge``: 内容变少的照常占名额; 钉住的好备份不占名额、不删, 直到用户按表确认
(状态见 ``backup_state``). 做备份时登记的行数、指纹、版本写在备份旁的 ``<备份>.json``, 之后检查先和它对,
对不上算损坏. 一个库判为完整的备份不足 3 份时这次一份都不删, 最新的 3 份完整备份总是留着.
正在用的库比最新一份备份少了一半以上, 或读不到: 这个库这次一份都不删.

自己留下、满一天的 ``.part``: 检查通过的改回正式名, 损坏的移走.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Callable, Collection, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog

from ..sources.safeopen import sqlite_uri
from ..utils.path import is_name_surrogate_dir
from ..utils.replace import replace_with_retry
from . import backup_trash
from .backup_check import CheckResult, CheckState, check_backup, digest_of, live_table_counts
from .backup_entries import SUFFIX as ENTRIES_SUFFIX
from .backup_entries import (
    TABLES as ENTRY_TABLES,
)
from .backup_entries import (
    Entries,
    Removals,
    export_lost,
    film_key,
    load_entries,
    lost_pins,
    only_here,
    read_entries,
    recorded_count,
    save_entries,
)
from .backup_files import append_line, write_atomic, write_json
from .backup_judge import NOISE_TABLES, Candidate, Judgement, Pin, Verdict, dropped_column, judge, merge_pin
from .backup_seal import (
    PIN_SUFFIX,
    SEAL_SUFFIX,
    Print,
    Seal,
    copy_here,
    find_markers,
    marker_path,
    merge_markers,
    moved_here,
    print_data,
    print_of,
    same_file,
    seal_data,
    write_marker,
)
from .backup_state import (
    LOG_FILE,
    PINS_FILE,
    STATE_FILES,
    VERIFIED_FILE,
    PinMark,
    State,
    declared_removals,
    ensure_state,
    ignores_data,
    load_ignores,
    load_state,
    merge_pin_markers,
    pin_data,
    pin_marker_path,
    save_state,
    sync_pin_markers,
    write_pin_marker,
)
from .removal_log import recorded_removals

logger = structlog.get_logger()

BACKUP_DIRNAME = "backups"
LAST_RUN_FILE = "last-run.json"
CONFIRMED_FILE = "confirmed.json"
MANIFEST_SUFFIX = ".json"
_TRACES = frozenset(
    (
        *STATE_FILES,
        LOG_FILE,
        VERIFIED_FILE,
        LAST_RUN_FILE,
        CONFIRMED_FILE,
        "daily.json",
        "daily-others.json",
        backup_trash.TRASH_DIRNAME,
    )
)
"""``backups/`` 里有其中任何一样 (或备份的登记、清单、人工数据小文件), 就是做过备份或清理了."""
TOP_TRACE = "backups.started"
"""数据目录顶层的记号: 整个 ``backups/`` 没了也认得出不是第一次."""
_TOP_SIDECARS = tuple(f".bak{suffix}" for suffix in (MANIFEST_SUFFIX, ENTRIES_SUFFIX, SEAL_SUFFIX, PIN_SUFFIX))

OVER_NOTICE = timedelta(days=1)
"""只减其它库还超总量时, 提醒满这么久才动主库的每天 / 每周那几份."""
RECENT_WINDOW = timedelta(minutes=10)
"""相隔不到这么久且内容相同的几份算同一份; 做完不到这么久的不删."""
STALE_PART_AGE = timedelta(days=1)
"""``.part`` 与没了主文件的旁文件放这么久还在, 就是写它 / 删它的那次已经结束了."""
RECHECK_AGE = timedelta(days=7)
"""检查通过的结果用这么久, 之后重查一次 (硬盘上的文件会坏)."""

MAIN_TABLES: dict[str, tuple[str, ...]] = {
    "amane.db": ("metadata", "media_files", "actors"),
    "sources.db": ("snapshots", "page_fetches"),
    "raw-pages.db": ("pages",),
    "lineage.db": ("field_values", "identity_judgments"),
    "translations.db": ("translations",),
    "llm_rulings.db": ("rulings",),
    "outputs.db": ("outputs",),
    "performer-lists.db": ("list_actors", "list_works"),
}
"""和正在用的库比行数时只看这些表; 别的表 (任务队列、缓存) 清空是正常的."""
UNMAPPED_MIN_ROWS = 100
"""不在对照里的库: 看前一份里行数不少于这么多的表."""

_GIB = 1024**3
_SIDECARS = ("-wal", "-shm")
_PART_SIDECARS = (*_SIDECARS, "-journal")
_EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
"""比这还早的文件时间是坏的."""
_OWN_PART = re.compile(r"(?P<db>[^\\/]+?\.db)\.pre-migrate-.+-\d{8}T\d{12}Z\.bak\.part")
"""只认 ``backup_sqlite_database`` 自己起名的半成品."""
_STAMP = re.compile(r"(\d{8})T(\d{4}(?:\d{2})?)\d*Z")
_TRASH_REL = f"{BACKUP_DIRNAME}/{backup_trash.TRASH_DIRNAME}/"

_APPLY_LOCK = threading.Lock()
_CACHE_LOCK = threading.RLock()
"""``verified.json`` 的读和写 (页面读、后台写)."""


@dataclass(frozen=True)
class RetentionPolicy:
    keep_last: int = 3
    keep_days: int = 4
    keep_weeks: int = 3
    max_total_gb: float = 20.0
    """全部库的备份合计上限; 0 表示不限."""
    min_good: int = 3
    """一个库判为完整的备份不足这么多时, 这个库一份都不删."""
    over_keep_days: int = 2
    """(Q618) 超总量要减主库时, 最近这么多份每日备份不删."""
    over_keep_weeks: int = 1
    """(Q618) 同上, 每日那几份之外最近这么多份每周备份不删."""


@dataclass(frozen=True)
class BackupItem:
    db: str
    path: Path
    when: datetime
    size: int
    """主文件与 ``-wal`` / ``-shm`` 合计."""
    digest: str | None = None
    """内容指纹; ``None`` (还没算过) 时不和任何一份合并."""
    held: bool = False
    """钉住的: 内容变少之前的最后一份好备份, 不占名额、不删."""


class KeepReason(StrEnum):
    LATEST = "latest"
    DAILY = "daily"
    WEEKLY = "weekly"
    RECENT = "recent"
    FAILED_CHECK = "failed_check"
    NO_VERIFIED = "no_verified"
    BEFORE_DROP = "before_drop"
    LIVE_DROPPED = "live_dropped"
    LIVE_UNREADABLE = "live_unreadable"
    UNCHECKABLE = "uncheckable"
    FUTURE = "future"
    TIME_UNKNOWN = "time_unknown"
    TOO_FEW_GOOD = "too_few_good"
    RECORDS_DAMAGED = "records_damaged"
    SEALED = "sealed"
    PIN_MISSING = "pin_missing"


class DropReason(StrEnum):
    EXPIRED = "expired"
    DUPLICATE = "duplicate"
    OVER_LIMIT = "over_limit"
    STALE_PART = "stale_part"
    ORPHAN_SIDECAR = "orphan_sidecar"


class WarningCode(StrEnum):
    DIR_UNREADABLE = "dir_unreadable"
    """(fork, Q619) ``backups`` 不是文件夹或读不了; ``target`` 是它的路径."""
    NO_VERIFIED = "no_verified"
    FAILED_CHECK = "failed_check"
    OVER_LIMIT = "over_limit"
    DELETE_FAILED = "delete_failed"
    DROPPED = "dropped"
    """内容变少了; ``target`` 是为此钉住的那份."""
    REDUCED = "reduced"
    """内容变少了, 但前面没有可钉的好备份; ``target`` 是变少的那份."""
    SEALED = "sealed"
    """记录丢了, 当时在场的备份封存了; ``target`` 是份数."""
    SEALED_MISSING = "sealed_missing"
    """封存的那份找不到了."""
    RECORDS_DAMAGED = "records_damaged"
    """``target`` 这份记录缺了、坏了或写不进: 这一轮一份都不删."""
    MAIN_OVER = "main_over"
    """只减其它库还超总量: ``at`` 起减主库的每天 / 每周那几份."""
    TRASH_UNIQUE = "trash_unique"
    """回收文件夹里的 ``target`` 还有别处没有的条目 (或核对不了), 到期也不真删."""
    LOW_DISK = "low_disk"
    """``target`` 是剩余空间."""
    PIN_MISSING = "pin_missing"
    """钉住的那份找不到了 (改名、挪位置认得出的不算); 那个库先不清."""
    TOO_FEW_GOOD = "too_few_good"
    """``target`` 是库名."""
    LIVE_DROPPED = "live_dropped"
    """正在用的库比最新备份少了一半以上; ``target`` 是库名."""
    LIVE_UNREADABLE = "live_unreadable"
    """正在用的库读不到, 没法比."""
    UNCHECKABLE = "uncheckable"
    """这份备份打不开 / 读不了, 没检查成."""
    FUTURE_TIME = "future_time"
    TIME_UNKNOWN = "time_unknown"
    BACKUPS_IS_LINK = "backups_is_link"


@dataclass(frozen=True)
class RetentionWarning:
    code: WarningCode
    target: str
    table: str = ""
    before: int = 0
    after: int = 0
    at: datetime | None = None
    """发现少了的那份备份的时间 (``live_dropped`` 时是最新备份的时间)."""
    recorded: int = 0
    """少掉的里面有删除记录的条数."""


_MAIN_DB = "amane.db"


@dataclass
class Selection:
    keep: dict[Path, list[KeepReason]] = field(default_factory=dict)
    drop: dict[Path, DropReason] = field(default_factory=dict)
    main_over: bool = False
    """超总量, 这次还没动主库 (先提醒)."""
    over_limit: bool = False
    """减到只剩各库最近几份仍超过总量上限."""
    floor_bytes: int = 0
    """(Q618) 超总量时怎么减也减不掉的合计 (含不参与分层的)."""


def select_keep(
    items: Sequence[BackupItem],
    policy: RetentionPolicy,
    tz: tzinfo | None = None,
    *,
    complete: Collection[Path] = (),
    full: Collection[Path] = (),
    other_bytes: int = 0,
    trim_main: bool = True,
) -> Selection:
    """纯计算: 哪些留、为什么, 哪些删、为什么. ``tz`` 为 ``None`` 时用系统本地时区.

    ``complete``: 判为完整的备份; ``full``: 其中没有比未确认的变少之前少的. 每个库两组各自最新的 ``min_good`` 份总是留. ``other_bytes``: 不参与分层但占着地方的
    (损坏的、时间异常的), 只算进总量提醒.
    """
    selection = Selection()
    by_db: dict[str, list[BackupItem]] = {}
    for item in items:
        by_db.setdefault(item.db, []).append(item)

    for group in by_db.values():
        group.sort(key=lambda i: (i.when, str(i.path)), reverse=True)
        unique: list[BackupItem] = []
        newest: dict[str, datetime] = {}
        for item in group:
            # 以同内容里最后一份为基准, 不做链式合并: 每隔几分钟一份时不会整串并成一份
            last = newest.get(item.digest) if item.digest is not None else None
            if not item.held and last is not None and last - item.when < RECENT_WINDOW:
                selection.drop[item.path] = DropReason.DUPLICATE
                continue
            if item.digest is not None:
                newest[item.digest] = item.when
            unique.append(item)

        reasons: dict[Path, list[KeepReason]] = {}
        slotted = [item for item in unique if not item.held]
        for item in slotted[: policy.keep_last]:
            reasons.setdefault(item.path, []).append(KeepReason.LATEST)
        tiers: list[tuple[KeepReason, int, Callable[[datetime], object]]] = [
            (KeepReason.DAILY, policy.keep_days, lambda w: w.date()),
            (KeepReason.WEEKLY, policy.keep_weeks, lambda w: w.isocalendar()[:2]),
        ]
        for reason, count, bucket in tiers:
            seen: set[object] = set()
            for item in slotted:
                key = bucket(item.when.astimezone(tz))
                if key in seen:
                    continue
                if len(seen) >= count:
                    break
                seen.add(key)
                reasons.setdefault(item.path, []).append(reason)
        for members in (complete, full):
            for item in [item for item in unique if item.path in members][: policy.min_good]:
                # 已经按别的理由留下的也要记上「最新」: 超总量时只有它不删
                kept_for = reasons.setdefault(item.path, [])
                if KeepReason.LATEST not in kept_for:
                    kept_for.append(KeepReason.LATEST)
        for item in unique:
            if item.held:
                reasons.setdefault(item.path, []).append(KeepReason.BEFORE_DROP)
        for item in unique:
            if item.path in reasons:
                selection.keep[item.path] = reasons[item.path]
            else:
                selection.drop[item.path] = DropReason.EXPIRED

    if policy.max_total_gb > 0:
        limit = policy.max_total_gb * _GIB
        kept = [i for i in items if i.path in selection.keep]
        total = sum(i.size for i in kept)
        # (Q618) 主库留最近几份每日备份和这之外最近几份每周备份
        main = sorted((i for i in kept if i.db == _MAIN_DB), key=lambda i: (i.when, str(i.path)), reverse=True)
        daily = [i.path for i in main if KeepReason.DAILY in selection.keep[i.path]][: policy.over_keep_days]
        weekly = [i.path for i in main if KeepReason.WEEKLY in selection.keep[i.path] and i.path not in daily]
        spared = {*daily, *weekly[: policy.over_keep_weeks]}
        fixed = {i.path for i in kept if i.held or KeepReason.LATEST in selection.keep[i.path]} | spared
        selection.floor_bytes = sum(i.size for i in kept if i.path in fixed) + other_bytes
        # 先减其它库的, 还超才动主库的每天 / 每周那几份
        for item in sorted(kept, key=lambda i: (i.db == _MAIN_DB, i.when, str(i.path))):
            if total <= limit:
                break
            if item.path in fixed:
                continue
            if item.db == _MAIN_DB and not trim_main:
                selection.main_over = True
                break
            del selection.keep[item.path]
            selection.drop[item.path] = DropReason.OVER_LIMIT
            total -= item.size
        selection.over_limit = not selection.main_over and total + other_bytes > limit
        if selection.over_limit:  # (Q618) 停下时还占着的全部才是「至少需要」: 坏备份等顶超时好备份不会减到下限
            selection.floor_bytes = total + other_bytes
    return selection


def backup_stamp(name: str) -> datetime | None:
    """文件名里最后一个 UTC 时刻; 没有或不是合法日期返回 ``None``."""
    matches = _STAMP.findall(name)
    if not matches:
        return None
    day, clock = matches[-1]
    try:
        return datetime.strptime(day + clock.ljust(6, "0"), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


@dataclass(frozen=True)
class _Found:
    item: BackupItem
    rel: str
    mtime: datetime
    signature: list[int]
    """主文件与 ``-wal`` 的 (大小, 修改时间): 变了就要重新检查."""
    odd: KeepReason | None = None
    """时间在未来或看不出来: 留着, 不参与任何计算."""
    recent: bool = False
    """做完 (改过、建出来) 不到 10 分钟."""


def _regular(path: Path) -> os.stat_result | None:
    """普通文件的 ``lstat``; 链接、目录、不存在都返回 ``None``."""
    try:
        st = path.lstat()
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _signature(path: Path) -> list[int] | None:
    st = _regular(path)
    if st is None:
        return None
    wal = _regular(path.with_name(path.name + "-wal"))
    return [st.st_size, st.st_mtime_ns, *([wal.st_size, wal.st_mtime_ns] if wal is not None else [])]


def _file_time(seconds: float) -> datetime | None:
    """文件时间; 超出能表示的范围或明显不对返回 ``None``."""
    try:
        value = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)
    except OverflowError, ValueError:
        return None
    return value if value >= _EARLIEST else None


def _birth_seconds(st: os.stat_result) -> float | None:
    """创建时间; 这个系统拿不到返回 ``None``."""
    return getattr(st, "st_birthtime", None)


def _found(data_dir: Path, path: Path, db: str, now: datetime) -> _Found | None:
    st = _regular(path)
    signature = _signature(path)
    if st is None or signature is None:
        return None
    size = st.st_size
    for suffix in _SIDECARS:
        side = _regular(path.with_name(path.name + suffix))
        size += side.st_size if side is not None else 0
    mtime = _file_time(st.st_mtime)
    stamp = backup_stamp(path.name)
    when = stamp or mtime
    birth_seconds = _birth_seconds(st)
    birth = _file_time(birth_seconds) if birth_seconds is not None else None
    latest_possible = now + RECENT_WINDOW
    odd: KeepReason | None = None
    if mtime is None or when is None or when < _EARLIEST:
        odd = KeepReason.TIME_UNKNOWN
    elif max(when, mtime) > latest_possible:
        odd = KeepReason.FUTURE
    touched = [t for t in (when, mtime, birth) if t is not None and t <= latest_possible]
    item = BackupItem(db=db, path=path, when=when if when and when >= _EARLIEST else _EARLIEST, size=size)
    return _Found(
        item=item,
        rel=path.relative_to(data_dir).as_posix(),
        mtime=mtime or _EARLIEST,
        signature=signature,
        odd=odd,
        recent=bool(touched) and now - max(touched) < RECENT_WINDOW,
    )


def _entries(directory: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as entries:
            return sorted(entries, key=lambda e: e.name)
    except OSError:
        return []


def _is_link_dir(path: Path) -> bool:
    return path.is_symlink() or (path.is_dir() and is_name_surrogate_dir(path))


def _files(data_dir: Path) -> tuple[set[str], list[os.DirEntry[str]]]:
    """``(现有库名, 数据目录顶层与 backups/ 下的文件)``; 不进链接目录."""
    top = _entries(data_dir)
    databases = {e.name for e in top if e.name.endswith(".db") and e.is_file()}
    files = list(top)
    root = data_dir / BACKUP_DIRNAME
    trash = str(root / backup_trash.TRASH_DIRNAME)
    stack = [root] if root.is_dir() and not _is_link_dir(root) else []
    while stack:
        for entry in _entries(stack.pop()):
            if entry.path == trash:
                continue
            if entry.is_dir(follow_symlinks=False):
                if not (entry.is_junction() or is_name_surrogate_dir(Path(entry.path))):
                    stack.append(Path(entry.path))
            else:
                files.append(entry)
    return databases, files


def _database_of(name: str, databases: set[str]) -> str | None:
    """``<库名>.<说明>.bak`` 属于哪个库: 取现有库名里最长的那个."""
    if not name.endswith(".bak"):
        return None
    owners = [db for db in databases if name.startswith(f"{db}.") and len(name) > len(db) + len(".bak") + 1]
    return max(owners, key=len, default=None)


def _scan(data_dir: Path, now: datetime) -> list[_Found]:
    databases, files = _files(data_dir)
    found: list[_Found] = []
    for entry in files:
        db = _database_of(entry.name, databases)
        if db is None:
            continue
        backup = _found(data_dir, Path(entry.path), db, now)
        if backup is not None:
            found.append(backup)
    return found


def shrunk_tables(db: str, before: dict[str, int], after: dict[str, int]) -> dict[str, tuple[int, int]]:
    """主要表里从 ``before`` 到 ``after`` 少了一半以上 (含清空、整张没了) 的: ``{表: (原行数, 现行数)}``."""
    mapped = MAIN_TABLES.get(db)
    if mapped is None:
        watched = [name for name, count in before.items() if count >= UNMAPPED_MIN_ROWS]
    else:
        watched = [name for name in mapped if before.get(name, 0) > 0]
    return {name: (before[name], after.get(name, 0)) for name in watched if after.get(name, 0) * 2 < before[name]}


def _read_cache(data_dir: Path) -> dict[str, Any]:
    with _CACHE_LOCK:
        try:
            data = json.loads((data_dir / BACKUP_DIRNAME / VERIFIED_FILE).read_text(encoding="utf-8"))
        except OSError, ValueError, RecursionError:
            return {}
    return data if isinstance(data, dict) else {}


def _write_cache(data_dir: Path, cache: dict[str, Any]) -> None:
    """写不进去只记警告: 下次重查就是, 不能让整轮停掉."""
    try:
        write_json(data_dir / BACKUP_DIRNAME / VERIFIED_FILE, cache)
    except OSError:
        logger.warning("backup check results not saved", data_dir=str(data_dir), exc_info=True)


@dataclass(frozen=True)
class _Cached:
    result: CheckResult
    checked_at: datetime | None


def _cached(cache: dict[str, Any], found: _Found) -> _Cached | None:
    """记下的检查结果; 文件变过或记录读不懂返回 ``None`` (重新检查)."""
    entry = cache.get(found.rel)
    if not isinstance(entry, dict) or entry.get("signature") != found.signature:
        return None
    try:
        sha256 = entry["sha256"]
        result = CheckResult(
            state=CheckState(entry["state"]),
            sha256=None if sha256 is None else str(sha256),
            rows={str(k): int(v) for k, v in entry["rows"].items()},
            detail=str(entry.get("detail", "")),
            version=str(entry.get("version", "")),
        )
    except KeyError, TypeError, ValueError, AttributeError, OverflowError:
        return None
    try:
        checked_at = datetime.fromisoformat(entry["checked_at"]).astimezone(UTC)
    except KeyError, TypeError, ValueError, OverflowError:
        checked_at = None
    return _Cached(result, checked_at)


def _remember(data_dir: Path, rel: str, signature: list[int], result: CheckResult, checked_at: datetime | None) -> None:
    with _CACHE_LOCK:
        cache = _read_cache(data_dir)
        cache[rel] = {
            "signature": signature,
            **asdict(result),
            "checked_at": None if checked_at is None else checked_at.isoformat(),
        }
        _write_cache(data_dir, cache)


def _neighbours(found: list[_Found]) -> set[Path]:
    """10 分钟内同一个库还有别的备份的: 只有这些要算指纹."""
    near: set[Path] = set()
    previous: dict[str, _Found] = {}
    for backup in sorted(found, key=lambda f: (f.item.when, f.rel)):
        before = previous.get(backup.item.db)
        if before is not None and backup.item.when - before.item.when < RECENT_WINDOW:
            near.update((before.item.path, backup.item.path))
        previous[backup.item.db] = backup
    return near


def manifest_path(backup: Path) -> Path:
    return backup.with_name(backup.name + MANIFEST_SUFFIX)


def write_manifest(backup: Path, check: CheckResult) -> None:
    """做完核对过后登记; 写不进去只记警告 (按没登记的备份对待)."""
    data: dict[str, Any] = {"rows": check.rows, "version": check.version}
    if check.sha256:
        data["sha256"] = check.sha256
    try:
        write_json(manifest_path(backup), data)
    except OSError:
        logger.warning("backup manifest not saved", backup=str(backup), exc_info=True)


def _read_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return {}
    return data if isinstance(data, dict) else {}


def _manifest(backup: Path) -> dict[str, Any] | None:
    """读得懂的登记; 没有或写坏了返回 ``None``."""
    saved = _read_dict(manifest_path(backup))
    return saved if isinstance(saved.get("rows"), dict) else None


def _against_manifest(path: Path, check: CheckResult) -> CheckResult:
    """和做备份时的登记对; 指纹一时算不出记「没能检查」, 下次再对."""
    saved = _manifest(path)
    if check.state not in (CheckState.OK, CheckState.EMPTY) or saved is None:
        return check
    # 有值行数只比两边都数了的列: 以后多数一列、某列改名删掉, 旧登记不算对不上
    counted = {k for k in {*saved["rows"], *check.rows} if "#" not in k or (k in saved["rows"] and k in check.rows)}
    differ = ["rows"] if any(saved["rows"].get(k) != check.rows.get(k) for k in counted) else []
    if saved.get("version") != check.version:
        differ.append("version")
    if saved.get("sha256"):
        if check.sha256 is None:
            return replace(check, state=CheckState.UNKNOWN, detail="digest not readable")
        if saved["sha256"] != check.sha256:
            differ.append("sha256")
    if not differ:
        return check
    return replace(check, state=CheckState.BAD, detail=f"differs from manifest: {', '.join(differ)}")


def _removed_tables(db: str) -> frozenset[str]:
    return declared_removals(Path(__file__).parent / "migrations" / "versions") if db == "amane.db" else frozenset()


def _entry_lists(
    found: list[_Found], checks: dict[Path, CheckResult | None], *, repair: bool = False
) -> dict[str, Entries]:
    """主库每份核对通过的备份的条目清单; ``repair`` 时缺了、坏了的从备份里重新读出来补上."""
    lists: dict[str, Entries] = {}
    for backup in found:
        check = checks[backup.item.path]
        if backup.item.db != _MAIN_DB or check is None or check.state is not CheckState.OK:
            continue
        entries = load_entries(backup.item.path)
        if entries is None and repair:
            try:
                entries = save_entries(backup.item.path)
            except OSError, sqlite3.Error:
                logger.warning("backup entry list not saved", backup=str(backup.item.path), exc_info=True)
        if entries is not None:
            lists[backup.rel] = entries
    return lists


def _removals(data_dir: Path) -> Removals:
    """有据可查的删除; 在用库读不到时弃置包当没有 (结果是多钉)."""
    packed: dict[str, str] = {}
    try:
        uri = sqlite_uri(data_dir / _MAIN_DB, "ro")
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(discard_packs)")}
            variant = "variant" if "variant" in columns else "''"
            query = f"SELECT number, {variant}, max(written_at) FROM discard_packs GROUP BY 1, 2"
            packed = {film_key(n, v): str(at) for n, v, at in conn.execute(query)}
    except OSError, sqlite3.Error:
        pass
    return recorded_removals(data_dir, packed)


def _by_entry(
    data_dir: Path,
    found: list[_Found],
    candidates: list[Candidate],
    lists: dict[str, Entries],
    judged: Judgement,
    ignore: dict[str, set[str]],
    export: bool,
) -> None:
    """主库按条目比: 无故不见的钉住; 一次大批不见的, 数出其中有删除记录的."""
    backups = [(c.name, c.when, lists[c.name]) for c in candidates if c.name in lists]
    if len(backups) < 2:
        return
    paths = {f.rel: f.item.path for f in found}
    removals = _removals(data_dir)

    def keep_rows(rel: str, keys: list[str]) -> None:
        try:
            export_lost(paths[rel], keys, data_dir / BACKUP_DIRNAME)
        except OSError, ValueError, sqlite3.Error:
            logger.warning("lost actor rows not exported", backup=rel, exc_info=True)

    for rel, pin in list(judged.pins.items()):
        after = next((e for _, at, e in backups if at == pin.at), None)
        if rel in lists and after is not None:
            seen = next(at for name, at, _ in backups if name == rel)
            count = sum(recorded_count(t, lists[rel], after, removals, seen) for t in pin.tables if t in ENTRY_TABLES)
            judged.pins[rel] = replace(pin, recorded=count)
    for rel, pin in lost_pins(backups, removals, ignore, keep_rows if export else None).items():
        judged.pins[rel] = merge_pin(judged.pins.get(rel), pin)


@dataclass
class _Followed:
    missing_pins: list[str] = field(default_factory=list)
    missing_sealed: list[str] = field(default_factory=list)
    moved: list[tuple[str, str]] = field(default_factory=list)
    """``(原来的相对路径, 现在的)``."""
    revived: list[str] = field(default_factory=list)
    """重新钉上的: 「不用再找」过又出现了, 或和找不到的那份内容一样."""
    resealed: list[str] = field(default_factory=list)
    """重新封存的: 「不用再找」或移走过原处又有了文件, 或和那一份内容一样."""


_DIGESTS: dict[tuple[str, int, int], str] = {}
"""``(路径, 大小, 修改时间)`` -> 内容指纹: 备份写完就不再改, 打开页面、清理各算一遍没有必要. 只在本进程里记."""


def _remembered_digest(path: Path) -> str | None:
    st = _regular(path)
    if st is None:
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    if (known := _DIGESTS.get(key)) is None and (known := digest_of(path)) is not None:
        _DIGESTS[key] = known
    return known


def _follow(data_dir: Path, found: list[_Found], checks: dict[Path, CheckResult | None], state: State) -> _Followed:
    """钉住和封存的备份改名、挪了位置时按大小、修改时间和指纹找到它, 把钉子与封存转过去 (改 ``state``); 找不到的列出来."""
    by_rel = {f.rel: f for f in found}
    databases, _ = _files(data_dir)

    # 标记和状态里记过的指纹直接用 (大小、修改时间没变时)
    for rel, mark in [*state.prints.items(), *((r, s.mark) for r, s in state.sealed.items() if s.mark)]:
        if mark.sha256:
            _DIGESTS.setdefault((str(data_dir / rel), mark.size, mark.mtime_ns), mark.sha256)

    def digest(path: Path) -> str | None:
        check = checks.get(path)
        return check.sha256 if check is not None and check.sha256 else _remembered_digest(path)

    result = _Followed()

    def elsewhere(rel: str, mark: Print) -> list[_Found]:
        db = _database_of(Path(rel).name, databases)
        return [f for f in found if f.rel != rel and f.item.db == db and moved_here(f.item.path, mark, digest)]

    def copies(rel: str, mark: Print) -> list[_Found]:
        db = _database_of(Path(rel).name, databases)
        return [f for f in found if f.rel != rel and f.item.db == db and copy_here(f.item.path, mark, digest)]

    def is_sealed(rel: str) -> bool:
        return (held := state.sealed.get(rel)) is not None and not held.released

    def fill_pin(kept: list[str], pin: Pin) -> None:
        """``kept`` 是已经钉着的同内容备份: 都缺 ``pin`` 里的某张表时并进其中一份, 原来那份放开后这张表的记录还在."""
        if any(pin.tables.keys() <= state.pins[rel].tables.keys() for rel in kept):
            return
        target = min(kept)
        state.pins[target] = merge_pin(state.pins[target], pin)
        result.revived.append(target)

    def also_keep(rel: str, mark: Print, pin: Pin | None, seal: Seal | None) -> None:
        """内容和 ``rel`` 那份一样的备份里至少钉住、封存一份; 已经有一份保着就不再加 (内容没变过的库每份都一样).
        它缺的钉住的表并进去. ``rel`` 的记录不动."""
        twins = copies(rel, mark)
        if not twins:
            return
        held = elsewhere(rel, mark) + twins
        other = min(twins, key=lambda f: f.rel)
        own = print_of(other.item.path, mark.sha256)
        if pin is not None:
            if pinned := [f.rel for f in held if f.rel in state.pins]:
                fill_pin(pinned, pin)
            else:
                state.pins[other.rel] = pin
                if own is not None:
                    state.prints.setdefault(other.rel, own)
                result.revived.append(other.rel)
        if seal is not None and not any(is_sealed(f.rel) for f in held):
            state.sealed[other.rel] = replace(seal, released=False, mark=own)
            result.resealed.append(other.rel)

    # 「不用再找」过的又出现了 (原处, 或改了名、挪了位置): 重新钉上
    for rel, gone in list(state.dismissed.items()):
        back = [rel] if rel not in state.pins and _regular(data_dir / rel) is not None else []
        kept: list[str] = []  # 已经钉着的同内容备份
        if gone.mark is not None:  # 只认这一次 (记录随即去掉), 内容一样的也钉一份
            exact = [f.rel for f in elsewhere(rel, gone.mark)]
            twins = sorted(f.rel for f in copies(rel, gone.mark))
            back += exact
            kept = [other for other in exact + twins if other in state.pins]
            if twins and not kept:
                back.append(twins[0])
        if not back and kept:  # 有一份保着了: 原处「不用再找」的标记照改名处理掉, 以后不再往别的备份上钉
            fill_pin(kept, gone.pin)
            result.moved.append((rel, kept[0]))
            del state.dismissed[rel]
            continue
        if not back:
            continue
        for other in back:
            state.pins[other] = merge_pin(state.pins.get(other), gone.pin)
            if gone.mark is not None and same_file(data_dir / other, gone.mark, digest):
                state.prints[other] = gone.mark
            elif other == rel:
                state.prints.pop(other, None)  # 原处换了内容: 按现在这份重新记
            if other != rel:
                result.moved.append((rel, other))
            result.revived.append(other)
        del state.dismissed[rel]
    # 移走或「不用再找」过的封存备份又出现 (原处, 或换了名字、位置): 重新封存
    for rel, seal in list(state.sealed.items()):
        if not seal.released:
            continue
        if _regular(data_dir / rel) is not None:
            same = seal.mark is None or same_file(data_dir / rel, seal.mark, digest)
            state.sealed[rel] = replace(seal, released=False, mark=seal.mark if same else print_of(data_dir / rel))
            result.resealed.append(rel)
            if same:
                continue
        if seal.mark is None:
            continue
        for back_as in elsewhere(rel, seal.mark):
            if back_as.rel not in state.sealed:
                state.sealed[back_as.rel] = replace(seal, released=False)
                result.moved.append((rel, back_as.rel))
        also_keep(rel, seal.mark, None, seal)
    expected = set(state.pins) | {rel for rel, seal in state.sealed.items() if not seal.released}
    for rel in sorted(expected):
        seal = state.sealed.get(rel)
        mark = state.prints.get(rel) or (seal.mark if seal else None)
        here = rel in by_rel
        in_place = (here or rel.startswith(_TRASH_REL)) and _regular(data_dir / rel) is not None
        if in_place and (mark is None or same_file(data_dir / rel, mark, digest)):
            continue
        same = [] if mark is None else elsewhere(rel, mark)
        if not same:
            (result.missing_pins if rel in state.pins else result.missing_sealed).append(rel)
            # 照样报找不到; 内容一样的先保住, 用户点了「不用再找」它也还在
            if mark is not None:  # 没记过指纹的认不出内容, 只能照样报找不到
                also_keep(rel, mark, state.pins.get(rel), seal)
            continue
        pin = state.pins.get(rel)
        for other in same:  # 认不准是哪一份时都钉住: 只会多留
            if pin is not None:
                state.pins[other.rel] = merge_pin(state.pins.get(other.rel), pin)
                if mark is not None:
                    state.prints[other.rel] = mark
            if seal is not None:
                state.sealed[other.rel] = replace(seal, released=False)
            result.moved.append((rel, other.rel))
        if not here:
            state.pins.pop(rel, None)
            state.sealed.pop(rel, None)
            state.prints.pop(rel, None)
    return result


def _seal_targets(data_dir: Path, found: list[_Found]) -> list[str]:
    """在场的全部备份, 回收文件夹里的也算."""
    trashed = backup_trash.listing(data_dir / BACKUP_DIRNAME)
    return [f.rel for f in found] + [
        path.relative_to(data_dir).as_posix() for item in trashed for path in item.mains if path.name.endswith(".bak")
    ]


def _seal_all(data_dir: Path, found: list[_Found], state: State, now: datetime) -> list[str]:
    """把在场的备份记为封存 (改 ``state``), 返回它们的相对路径."""
    targets = _seal_targets(data_dir, found)
    for rel in targets:
        old = state.sealed.get(rel)
        if old is None:
            state.sealed[rel] = Seal(now, state.damaged, print_of(data_dir / rel))
        else:
            state.sealed[rel] = replace(old, released=False, mark=old.mark or print_of(data_dir / rel))
    return targets


def _mark_sealed(data_dir: Path, rel: str, seal: Seal) -> None:
    """标记与清理记录各记一笔; 写不进只记警告 (状态文件里还有)."""
    try:
        write_marker(data_dir / rel, seal)
        _append_log(data_dir, {"event": "sealed", "time": datetime.now(UTC).isoformat(timespec="seconds"),
                               "file": rel, **seal_data(seal)})  # fmt: skip
    except OSError:
        logger.warning("sealed backup not marked", file=rel, exc_info=True)


def _record_moves(data_dir: Path, followed: _Followed, state: State) -> None:
    for old, new in followed.moved:
        try:
            _append_log(data_dir, {"event": "moved", "time": datetime.now(UTC).isoformat(timespec="seconds"),
                                   "from": old, "file": new})  # fmt: skip
            if (seal := state.sealed.get(new)) is not None:
                write_marker(data_dir / new, seal)
            if (pin := state.pins.get(new)) is not None:  # 先把标记放到新位置, 再去掉原处的
                write_pin_marker(data_dir / new, PinMark(pin, state.prints.get(new)))
            if _regular(data_dir / old) is None:  # 跟着改过去了, 原处的标记不用了
                if old not in state.sealed:
                    marker_path(data_dir / old).unlink(missing_ok=True)
                if old not in state.pins and old not in state.dismissed:
                    pin_marker_path(data_dir / old).unlink(missing_ok=True)
        except OSError:
            logger.warning("moved backup not recorded", file=new, exc_info=True)
    for rel in followed.resealed:
        if (seal := state.sealed.get(rel)) is not None:
            _mark_sealed(data_dir, rel, seal)
    for rel in followed.revived:  # 记一笔钉住: 状态丢了按记录重放时不会又当成不用再找
        if (pin := state.pins.get(rel)) is not None:
            mark = state.prints.get(rel)
            record = {"event": "pinned", "time": datetime.now(UTC).isoformat(timespec="seconds"), "file": rel}
            try:
                _append_log(data_dir, record | pin_data(pin) | ({"print": print_data(mark)} if mark else {}))
            except OSError:
                logger.warning("revived pin not recorded", file=rel, exc_info=True)


@dataclass
class _Judged:
    judgement: Judgement
    state: State
    """合并过记下的钉子与历史最大之后要保存的状态."""


def _judge(
    data_dir: Path,
    found: list[_Found],
    checks: dict[Path, CheckResult | None],
    state: State,
    ignores: dict[str, dict[str, set[str]]],
    lists: dict[str, Entries],
    *,
    export: bool = False,
) -> _Judged:
    """全部库一起判; 名字是相对数据目录的路径. 记下过的钉子并进来 (变少的那份之后被删掉也还认)."""
    by_db: dict[str, list[Candidate]] = {}
    for backup in found:
        check = checks[backup.item.path]
        if backup.odd is None and check is not None and check.state is CheckState.OK:
            by_db.setdefault(backup.item.db, []).append(
                Candidate(
                    backup.rel,
                    backup.item.when,
                    check.rows,
                    check.version,
                    registered=_manifest(backup.item.path) is not None,
                )
            )
    result = Judgement()
    highs = dict(state.highs)
    for db, candidates in by_db.items():
        listed = [lists.get(c.name, {}) for c in candidates] if db == _MAIN_DB else []
        one = judge(
            candidates,
            # 每一份都有清单的表才按条目比
            by_entry=set.intersection(*(set(e) for e in listed)) if listed else (),
            noise=NOISE_TABLES.get(db, {}),
            ignore=ignores.get(db),
            highs=state.highs.get(db),
            removed=_removed_tables(db),
        )
        if db == _MAIN_DB:
            _by_entry(data_dir, found, candidates, lists, one, ignores.get(db, {}), export)
        result.verdicts.update(one.verdicts)
        result.pins.update(one.pins)
        result.reduced.update(one.reduced)
        result.noise.update(one.noise)
        highs[db] = one.highs
    pins = dict(state.pins)  # 这次看不见的也留着: 列不出来、临时移走又放回都不能丢钉子
    for rel, pin in result.pins.items():
        pins[rel] = merge_pin(pins.get(rel), pin)
    result.pins = pins
    return _Judged(result, replace(state, pins=pins, highs=highs))


def _latest(found: list[_Found], checks: dict[Path, CheckResult | None]) -> dict[str, tuple[_Found, CheckResult]]:
    latest: dict[str, tuple[_Found, CheckResult]] = {}
    for backup in sorted(found, key=lambda f: (f.item.when, f.rel)):
        check = checks[backup.item.path]
        if backup.odd is None and check is not None and check.state is CheckState.OK:
            latest[backup.item.db] = (backup, check)
    return latest


def _live_counts(
    data_dir: Path, found: list[_Found], latest: dict[str, tuple[_Found, CheckResult]]
) -> dict[str, dict[str, int] | None]:
    """每个库里要和最新备份比的那几张表现在的行数."""
    counts: dict[str, dict[str, int] | None] = {}
    for db in sorted({f.item.db for f in found}):
        watched = list(shrunk_tables(db, latest[db][1].rows, {})) if db in latest else []
        counts[db] = live_table_counts(data_dir / db, watched)
    return counts


@dataclass(frozen=True)
class PlanEntry:
    item: BackupItem
    name: str
    """相对数据目录的路径."""
    keep: bool
    reasons: list[KeepReason]
    drop_reason: DropReason | None
    checked: CheckState | None
    """``None`` 表示还没检查过."""
    verdict: Verdict | None = None
    """完整 / 内容变少 / 缺表; 没检查过或没通过检查时为 ``None``."""
    pinned: bool = False


@dataclass
class RetentionPlan:
    entries: list[PlanEntry]
    warnings: list[RetentionWarning]
    over_limit: bool
    main_over: bool = False
    """超总量, 这次先提醒, 还没动主库."""
    pins: dict[str, Pin] = field(default_factory=dict)
    """钉住的备份 (相对数据目录的路径)."""


def _full(
    found: list[_Found], checks: dict[Path, CheckResult | None], pins: dict[str, Pin], complete: set[Path]
) -> set[Path]:
    """完整的里面没有比未确认的变少之前少 5% 以上的: 只和前一份比时, 变少之后的备份也算完整."""
    db_of = {f.rel: f.item.db for f in found}
    lows: dict[str, list[tuple[datetime, str, int]]] = {}
    for rel, pin in pins.items():
        for table, (before, _) in pin.tables.items():
            if "~" in table:  # 按条目钉的, 没有行数可比
                continue
            lows.setdefault(db_of.get(rel, ""), []).append((pin.at, table, before))
    full: set[Path] = set()
    for backup in found:
        path = backup.item.path
        check = checks[path]
        rows = None if check is None else check.rows
        short = rows is not None and any(
            backup.item.when >= at and not dropped_column(table, rows) and (before - rows.get(table, 0)) * 20 >= before
            for at, table, before in lows.get(backup.item.db, ())
        )
        if path in complete and not short:
            full.add(path)
    return full


def _plan(
    found: list[_Found],
    checks: dict[Path, CheckResult | None],
    policy: RetentionPolicy,
    now: datetime,
    tz: tzinfo | None,
    judged: Judgement,
    records: State,
    live: dict[str, dict[str, int] | None],
    followed: _Followed,
) -> RetentionPlan:
    trim_main = records.over_since is not None and now - records.over_since >= OVER_NOTICE
    paused = records.seal_needed or bool(records.damaged)
    sealed = {f.item.path for f in found if f.rel in records.sealed}
    good: list[BackupItem] = []
    complete: dict[str, set[Path]] = {}
    for backup in found:
        check = checks[backup.item.path]
        if backup.odd is not None or backup.item.path in sealed:  # 封存的不占名额和总量
            continue
        if check is not None and check.state is CheckState.OK:
            good.append(replace(backup.item, digest=check.sha256, held=backup.rel in judged.pins))
            if judged.verdicts.get(backup.rel) is Verdict.GOOD:
                complete.setdefault(backup.item.db, set()).add(backup.item.path)
        # 还没检查过的: 试算时先当作可用; 刚做的可能还没写完, 不占名额
        elif check is None and not backup.recent:
            good.append(backup.item)
            complete.setdefault(backup.item.db, set()).add(backup.item.path)
    counted = {item.path for item in good}
    selection = select_keep(
        good,
        policy,
        tz,
        trim_main=trim_main,
        complete=set().union(*complete.values()),
        full=_full(found, checks, judged.pins, set().union(*complete.values())),
        other_bytes=sum(f.item.size for f in found if f.item.path not in counted | sealed),
    )
    verified_dbs = {item.db for item in good} | {
        f.item.db for f in found if f.item.path in sealed and (c := checks[f.item.path]) and c.state is CheckState.OK
    }
    too_few = {db for db in {f.item.db for f in found} if len(complete.get(db, ())) < policy.min_good}
    warnings: list[RetentionWarning] = []
    blocked: dict[str, KeepReason] = {}
    latest = _latest(found, checks)
    for db, counts in live.items():
        if counts is None:
            blocked[db] = KeepReason.LIVE_UNREADABLE
            warnings.append(RetentionWarning(WarningCode.LIVE_UNREADABLE, db))
        elif db in latest:
            backup, check = latest[db]
            for table, (before, after) in shrunk_tables(db, check.rows, counts).items():
                blocked[db] = KeepReason.LIVE_DROPPED
                warnings.append(RetentionWarning(WarningCode.LIVE_DROPPED, db, table, before, after, backup.item.when))
    databases = {f.item.db for f in found}
    for rel in (*followed.missing_pins, *followed.missing_sealed):
        if (db := _database_of(Path(rel).name, databases)) is not None:
            blocked[db] = KeepReason.PIN_MISSING
    names_db = {backup.rel: backup.item.db for backup in found}
    entries: list[PlanEntry] = []
    for backup in sorted(found, key=lambda f: (f.item.db, -f.item.when.timestamp(), f.rel)):
        path = backup.item.path
        check = checks[path]
        state = None if check is None else check.state
        reasons = list(selection.keep.get(path, []))
        drop = selection.drop.get(path)
        if path in sealed:
            reasons.append(KeepReason.SEALED)
        if state in (CheckState.BAD, CheckState.EMPTY):
            reasons.append(KeepReason.FAILED_CHECK)
            warnings.append(RetentionWarning(WarningCode.FAILED_CHECK, backup.rel))
        elif state is CheckState.UNKNOWN:
            reasons.append(KeepReason.UNCHECKABLE)
            warnings.append(RetentionWarning(WarningCode.UNCHECKABLE, backup.rel))
        if backup.odd is not None:
            reasons.append(backup.odd)
            code = WarningCode.FUTURE_TIME if backup.odd is KeepReason.FUTURE else WarningCode.TIME_UNKNOWN
            warnings.append(RetentionWarning(code, backup.rel))
        if backup.recent:
            reasons.append(KeepReason.RECENT)
        if backup.item.db not in verified_dbs:
            reasons.append(KeepReason.NO_VERIFIED)
        if backup.item.db in blocked:
            reasons.append(blocked[backup.item.db])
        verdict = judged.verdicts.get(backup.rel)
        if paused and drop is not None:
            reasons.append(KeepReason.RECORDS_DAMAGED)
        if backup.item.db in too_few and drop is not None:
            reasons.append(KeepReason.TOO_FEW_GOOD)
        pin = judged.pins.get(backup.rel)
        if pin is not None:
            if KeepReason.BEFORE_DROP not in reasons:
                reasons.append(KeepReason.BEFORE_DROP)
            warnings.extend(
                RetentionWarning(
                    WarningCode.DROPPED,
                    backup.rel,
                    table,
                    before,
                    after,
                    pin.at,
                    pin.recorded if table in ENTRY_TABLES else 0,
                )
                for table, (before, after) in pin.tables.items()
                if not pin.quiet
            )
        keep = bool(reasons)
        entries.append(
            PlanEntry(
                item=backup.item,
                name=backup.rel,
                keep=keep,
                reasons=reasons,
                drop_reason=None if keep else drop,
                checked=state,
                verdict=verdict,
                pinned=pin is not None,
            )
        )
    warnings.extend(
        RetentionWarning(WarningCode.NO_VERIFIED, db) for db in sorted({f.item.db for f in found} - verified_dbs)
    )
    # 没有可钉的好备份时也要告警
    pinned_times = {(names_db[rel], pin.at) for rel, pin in judged.pins.items() if rel in names_db}
    oldest: dict[str, _Found] = {}
    for backup in sorted(found, key=lambda f: (f.item.when, f.rel)):
        oldest.setdefault(backup.item.db, backup)
    for backup in oldest.values():  # 只有最早那份可能变少却没有可钉的
        shrunk = judged.reduced.get(backup.rel, {})
        if (backup.item.db, backup.item.when) not in pinned_times:
            warnings.extend(
                RetentionWarning(WarningCode.REDUCED, backup.rel, table, before, after, backup.item.when)
                for table, (before, after) in shrunk.items()
            )
    warnings.extend(RetentionWarning(WarningCode.RECORDS_DAMAGED, name) for name in records.damaged)
    count = sum(not seal.released for seal in records.sealed.values())
    if count and (records.notice or records.seal_needed):
        warnings.append(RetentionWarning(WarningCode.SEALED, str(count)))
    warnings.extend(RetentionWarning(WarningCode.PIN_MISSING, rel) for rel in followed.missing_pins)
    warnings.extend(RetentionWarning(WarningCode.SEALED_MISSING, rel) for rel in followed.missing_sealed)
    blocked_dbs = {e.item.db for e in entries if KeepReason.TOO_FEW_GOOD in e.reasons}
    warnings.extend(RetentionWarning(WarningCode.TOO_FEW_GOOD, db) for db in sorted(blocked_dbs))
    cap = f"{policy.max_total_gb:g} GB"
    if selection.over_limit:
        warnings.append(RetentionWarning(WarningCode.OVER_LIMIT, cap, after=selection.floor_bytes))
    if selection.main_over:
        notice = (records.over_since or now) + OVER_NOTICE
        warnings.append(RetentionWarning(WarningCode.MAIN_OVER, cap, after=selection.floor_bytes, at=notice))
    return RetentionPlan(
        entries=entries,
        warnings=warnings,
        over_limit=selection.over_limit,
        main_over=selection.main_over,
        pins=judged.pins,
    )


def _started(data_dir: Path) -> bool:
    """``backups/`` 或数据目录顶层有没有本程序的痕迹; 列不出来当有 (那几样记录就该在)."""
    try:
        with os.scandir(data_dir) as entries:
            if any(e.name == TOP_TRACE or e.name.endswith(_TOP_SIDECARS) for e in entries):
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        with os.scandir(data_dir / BACKUP_DIRNAME) as entries:
            names = [e.name for e in entries]
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return any(n in _TRACES or n.startswith("manual-") or n.endswith(_TOP_SIDECARS) for n in names)


def ensure_records(data_dir: Path) -> None:
    """第一次在 ``backups/`` 里留登记、清单之前先建好状态; 写不进只记警告 (之后清理会停下提醒)."""
    try:
        ensure_state(data_dir / BACKUP_DIRNAME, started=_started(data_dir))
        if not (data_dir / TOP_TRACE).exists():
            write_atomic(data_dir / TOP_TRACE, b"")
    except OSError:
        logger.warning("backup cleanup state not created", data_dir=str(data_dir), exc_info=True)


def _load(data_dir: Path) -> tuple[State, dict[str, dict[str, set[str]]]]:
    root = data_dir / BACKUP_DIRNAME
    state = load_state(root, started=_started(data_dir))
    markers, unread = find_markers(data_dir, BACKUP_DIRNAME)
    merge_markers(state.sealed, markers)
    unread += merge_pin_markers(state, data_dir, BACKUP_DIRNAME)
    if unread:  # 标记一时读不了: 这一轮不清、不覆盖, 下一轮再读
        state.damaged = (*state.damaged, *unread)
        state.busy = True
    if _unlistable(root):
        state.damaged = (*state.damaged, BACKUP_DIRNAME)
        state.busy = True
    return state, load_ignores(root / CONFIRMED_FILE)


@dataclass
class _Preview:
    """只读缓存算出来的结果."""

    found: list[_Found]
    checks: dict[Path, CheckResult | None]
    live: dict[str, dict[str, int] | None]
    state: State
    ignores: dict[str, dict[str, set[str]]]
    lists: dict[str, Entries]
    followed: _Followed = field(default_factory=_Followed)
    """试算里认出的改名、挪位置: 要存状态的调用方照着处理原处的标记."""


def _preview(data_dir: Path, now: datetime) -> _Preview:
    found = _scan(data_dir, now)
    cache = _read_cache(data_dir)
    cached = {f.item.path: _cached(cache, f) for f in found}
    checks = {path: None if entry is None else entry.result for path, entry in cached.items()}
    state, ignores = _load(data_dir)
    live = _live_counts(data_dir, found, _latest(found, checks))
    return _Preview(found, checks, live, state, ignores, _entry_lists(found, checks))


def _planned(
    view: _Preview, data_dir: Path, policy: RetentionPolicy, now: datetime, tz: tzinfo | None
) -> tuple[RetentionPlan, State]:
    if view.state.seal_needed:  # 下一次清理会封存; 现在就照封存了算
        _seal_all(data_dir, view.found, view.state, now)
    followed = view.followed = _follow(data_dir, view.found, view.checks, view.state)
    judged = _judge(data_dir, view.found, view.checks, view.state, view.ignores, view.lists)
    plan = _plan(view.found, view.checks, policy, now, tz, judged.judgement, view.state, view.live, followed)
    return plan, judged.state


def plan_retention(
    data_dir: Path, policy: RetentionPolicy, *, now: datetime | None = None, tz: tzinfo | None = None
) -> RetentionPlan:
    """只算不删、不读备份内容; 检查结果取自缓存, 另数一下正在用的库的主要表."""
    now = now or datetime.now(UTC)
    plan, _ = _planned(_preview(data_dir, now), data_dir, policy, now, tz)
    if _is_link_dir(data_dir / BACKUP_DIRNAME):
        plan.warnings.append(RetentionWarning(WarningCode.BACKUPS_IS_LINK, BACKUP_DIRNAME))
    return plan


class ConfirmError(Exception):
    """确认做不了: ``busy`` (正在清理) 或 ``changed`` (和用户看到的不一样了)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.moved = 0
        """批量移走中途失败时, 前面已经移走了几份."""


@dataclass(frozen=True)
class SeenPin:
    """用户在页面上看到的那次变少."""

    name: str
    at: datetime
    tables: dict[str, tuple[int, int]]


def _confirmation(
    data_dir: Path, seen: SeenPin, policy: RetentionPolicy, now: datetime
) -> tuple[RetentionPlan, RetentionPlan, State, dict[str, dict[str, set[str]]], _Followed]:
    """``(确认前的计划, 确认后的计划, 要保存的状态, 要保存的确认记录, 认出的改名)``; 和用户看到的不一致抛 ``changed``."""
    view = _preview(data_dir, now)
    if view.state.damaged:  # 等下一次清理补齐记录再确认
        raise ConfirmError("busy")
    before, state = _planned(view, data_dir, policy, now, None)
    followed = view.followed
    pin = before.pins.get(seen.name)
    if pin is None or pin.at != seen.at or pin.tables != seen.tables:
        raise ConfirmError("changed")
    db = next((f.item.db for f in view.found if f.rel == seen.name), "")
    newest = _latest(view.found, view.checks).get(db)
    if newest is None:  # 没有检查结果认不出最新一份: 等下一次清理重查完再确认
        raise ConfirmError("busy")
    last = newest[0]
    # 比它还新的 (还没检查过) 也不忽略
    older = {f.rel for f in view.found if f.item.db == db and f.rel != last.rel and f.item.when <= last.item.when}
    ignores = view.ignores
    for table in seen.tables:
        ignores.setdefault(db, {}).setdefault(table, set()).update(older)
        state.highs.get(db, {}).pop(table, None)  # 历史最大从现在的行数重新记
    del state.pins[seen.name]  # 只放开这一份上他看到的这几张表
    view.state = state
    after, _ = _planned(view, data_dir, policy, now, None)
    return before, after, state, ignores, followed


def confirm_preview(
    data_dir: Path, seen: SeenPin, policy: RetentionPolicy, *, now: datetime | None = None
) -> list[str]:
    """确认之后哪几份会变成可清的."""
    before, after, *_ = _confirmation(data_dir, seen, policy, now or datetime.now(UTC))
    kept = {e.name for e in before.entries if e.keep}
    return [e.name for e in after.entries if not e.keep and e.name in kept]


def confirm_pin(data_dir: Path, seen: SeenPin, policy: RetentionPolicy, *, now: datetime | None = None) -> None:
    """记下用户的确认; 不清理任何东西."""
    if not _APPLY_LOCK.acquire(blocking=False):
        raise ConfirmError("busy")
    try:
        _, _, state, ignores, followed = _confirmation(data_dir, seen, policy, now or datetime.now(UTC))
        root = data_dir / BACKUP_DIRNAME
        record = {
            "event": "confirmed",
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "file": seen.name,
            "tables": {t: list(v) for t, v in seen.tables.items()},
        }
        _append_log(data_dir, record)
        pin_marker_path(data_dir / seen.name).unlink(missing_ok=True)  # 先去标记: 存不成时状态里还钉着
        state.dismissed.pop(seen.name, None)
        _record_moves(data_dir, followed, state)  # 改过名的: 原处的标记不去掉, 下次又钉回来
        save_state(root, state)
        sync_pin_markers(data_dir, state)
        write_json(root / CONFIRMED_FILE, ignores_data(ignores))
    finally:
        _APPLY_LOCK.release()


def _unlistable(directory: Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            next(entries, None)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _fill_prints(data_dir: Path, state: State, checks: dict[Path, CheckResult | None]) -> None:
    """钉住和封存的记下指纹: 改名、挪位置后靠它认. 已经记过的不改 (原处换了内容要看得出来);
    当时文件被占、只记下大小和时间的, 这两样没变就补上内容指纹."""
    state.prints = {rel: mark for rel, mark in state.prints.items() if rel in state.pins}
    for rel in state.pins:
        path = data_dir / rel
        old = state.prints.get(rel)
        if (old is not None and old.sha256) or _regular(path) is None:
            continue
        check = checks.get(path)
        sha256 = check.sha256 if check is not None and check.sha256 else digest_of(path)
        mark = print_of(path, sha256)
        if mark is not None and (old is None or (mark.size, mark.mtime_ns) == (old.size, old.mtime_ns)):
            state.prints[rel] = mark
    for rel, seal in list(state.sealed.items()):
        path = data_dir / rel
        if seal.released or (seal.mark is not None and seal.mark.sha256) or path not in checks:
            continue
        check = checks[path]
        sha256 = check.sha256 if check is not None and check.sha256 else digest_of(path)
        if (mark := print_of(path, sha256)) and (seal.mark is None or mark.size == seal.mark.size):
            state.sealed[rel] = replace(seal, mark=mark)
            _mark_sealed(data_dir, rel, state.sealed[rel])


def _unwritten(data_dir: Path, exc: OSError) -> str:
    """写不进的是哪个文件 (状态文件报文件名, 标记报相对数据目录的路径); 系统没说就当状态文件."""
    target = exc.filename2 or exc.filename
    if target is None:
        return PINS_FILE
    path = Path(target)
    path = path.with_name(path.name.removesuffix(".tmp"))
    records = path.parent == data_dir / BACKUP_DIRNAME and path.suffix in (".json", ".jsonl")
    if records or not path.is_relative_to(data_dir):
        return path.name
    return path.relative_to(data_dir).as_posix()


def _record_state(
    data_dir: Path, plan: RetentionPlan, state: State, saved: State, noise: dict[str, Any], now: datetime
) -> str | None:
    """新钉的、新判损坏的、队列类表清空的各记一条清理记录, 再存状态 (顺带补齐坏了的那份).
    存不成返回写不进 (或读不了) 的文件, 存成返回 ``None``."""
    if state.busy:
        return PINS_FILE
    bad = sorted(e.name for e in plan.entries if e.checked is CheckState.BAD)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        for rel, pin in state.pins.items():
            if rel not in saved.pins or saved.pins[rel].tables != pin.tables:
                mark = state.prints.get(rel)
                record = {"event": "pinned", "time": stamp, "file": rel, **pin_data(pin)}
                _append_log(data_dir, record | ({"print": print_data(mark)} if mark else {}))
        for name in bad:
            if name not in saved.reported:
                _append_log(data_dir, {"event": "bad", "time": stamp, "file": name})
        for name, tables in noise.items():
            if name not in saved.reported:
                _append_log(data_dir, {"event": "emptied", "time": stamp, "file": name, "tables": tables})
        state.reported = sorted({*bad, *noise})
        if plan.main_over:
            state.over_since = state.over_since or now
        elif not any(e.drop_reason is DropReason.OVER_LIMIT and e.item.db == _MAIN_DB for e in plan.entries):
            state.over_since = None
        save_state(data_dir / BACKUP_DIRNAME, state)
        sync_pin_markers(data_dir, state)  # 标记写不进同样算没记下: 这一轮不清
    except OSError as exc:
        logger.warning("backup cleanup state not saved", data_dir=str(data_dir), exc_info=True)
        return _unwritten(data_dir, exc)
    return None


@dataclass(frozen=True)
class KeptBackup:
    """删某一份时同一个库留下的备份与它的核对结果."""

    file: str
    check: str


@dataclass(frozen=True)
class CleanupRecord:
    time: datetime
    file: str
    size_bytes: int
    reason: DropReason
    kept: list[KeptBackup]
    deleted: bool = True
    """文件还在原处 (没移走, 或又放回来了) 时为假."""


@dataclass
class RetentionResult:
    deleted: list[Path] = field(default_factory=list)
    """移进回收文件夹的 (原来的位置)."""
    freed_bytes: int = 0
    """这些一共多大."""
    purged: list[str] = field(default_factory=list)
    """从回收文件夹里真删的 (原来的相对路径)."""
    warnings: list[RetentionWarning] = field(default_factory=list)
    skipped: str | None = None
    """整轮没做的原因."""


def _writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError:
        return False
    return True


def apply_retention(
    data_dir: Path,
    policy: RetentionPolicy,
    *,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    stop: threading.Event | None = None,
) -> RetentionResult:
    """核对备份, 按规则把过期的移进回收文件夹, 处理残留的半成品和旁文件, 真删回收文件夹里到期的. 同一进程内串行."""
    with _APPLY_LOCK:
        now = now or datetime.now(UTC)
        found = _scan(data_dir, now)
        parts = _stale_parts(data_dir, now)
        orphans = _orphan_sidecars(data_dir, now)  # 半成品还在时它的登记不算没主
        root = data_dir / BACKUP_DIRNAME
        if _is_link_dir(root):
            logger.warning("backup cleanup skipped", reason="backups_is_link", data_dir=str(data_dir))
            return RetentionResult(skipped="backups_is_link")
        if not found and not parts and not orphans and not _started(data_dir):
            return RetentionResult()
        if not _writable(root):
            logger.warning("backup cleanup skipped", reason="not_writable", data_dir=str(data_dir))
            return RetentionResult(skipped="not_writable")
        result = RetentionResult()
        ensure_records(data_dir)
        saved, ignores = _load(data_dir)
        sealing = saved.seal_needed and not saved.busy
        paused = saved.seal_needed or bool(saved.damaged)
        for orphan in orphans:
            path = orphan.item.path
            if path.name.endswith("-wal") and _is_wal(path):
                _rejoin_wal(data_dir, orphan)  # 里面可能有主文件还没收进去的内容: 只还给主文件, 不单独移走
                continue
            if not paused and _unchanged(orphan):
                _move_out(data_dir, orphan, DropReason.ORPHAN_SIDECAR, [], result, now)
        for part in parts:
            if stop is not None and stop.is_set():
                result.skipped = "stopped"
                return result
            _settle_part(data_dir, part, result, now, paused=paused)
        if parts:
            found = _scan(data_dir, now)
        if sealing:
            damaged = saved.damaged
            targets = _seal_all(data_dir, found, saved, now)
            for rel in targets:
                _mark_sealed(data_dir, rel, saved.sealed[rel])
            saved.notice, saved.seal_needed = True, False
            try:
                save_state(root, saved)
            except OSError:
                logger.warning("backup cleanup state not saved", data_dir=str(data_dir), exc_info=True)
                saved.seal_needed = True
            result.warnings.extend(RetentionWarning(WarningCode.RECORDS_DAMAGED, name) for name in damaged)
        checks = _checked(data_dir, found, now, stop)
        if checks is None:
            result.skipped = "stopped"
            return result

        followed = _follow(data_dir, found, checks, saved)
        if not saved.busy:  # 有标记读不了时不写标记: 会盖掉里面的内容
            _record_moves(data_dir, followed, saved)
        lists = _entry_lists(found, checks, repair=True)
        live = _live_counts(data_dir, found, _latest(found, checks))
        judged = _judge(data_dir, found, checks, saved, ignores, lists, export=True)
        plan = _plan(found, checks, policy, now, tz, judged.judgement, judged.state, live, followed)
        result.warnings.extend(plan.warnings)
        _fill_prints(data_dir, judged.state, checks)
        if failed := _record_state(data_dir, plan, judged.state, saved, judged.judgement.noise, now):  # 先记下再移走
            paused = True
            if not saved.damaged:
                result.warnings.append(RetentionWarning(WarningCode.RECORDS_DAMAGED, failed))
        if not paused:
            _sweep(data_dir, plan, found, result, now, stop)
            if result.skipped is None:
                _purge_trash(
                    data_dir, plan, found, lists, ignores.get(_MAIN_DB, {}), result, now, judged.state, followed
                )
            if result.deleted or result.purged:
                try:
                    save_state(root, judged.state)  # 记下清理记录写到了哪
                except OSError:
                    logger.warning("backup cleanup state not saved", data_dir=str(data_dir), exc_info=True)
        free = backup_trash.free_bytes(root)
        if free is not None and free < backup_trash.LOW_DISK_BYTES:
            result.warnings.append(RetentionWarning(WarningCode.LOW_DISK, f"{free / _GIB:.1f} GB"))
        for warning in result.warnings:
            logger.warning("backup cleanup warning", code=warning.code.value, target=warning.target)
        _forget_missing(data_dir)
        return result


def check_backups(data_dir: Path, *, stop: threading.Event | None = None) -> None:
    """只检查、记下结果; 不移动、不删除、不改名任何备份."""
    with _APPLY_LOCK:
        now = datetime.now(UTC)
        found = _scan(data_dir, now)
        if found and _writable(data_dir / BACKUP_DIRNAME):
            ensure_records(data_dir)  # 检查结果也是痕迹: 有它没状态以后会当成记录丢了
            _checked(data_dir, found, now, stop)


@dataclass(frozen=True)
class ListedBackup:
    database: str
    name: str
    when: datetime
    size: int
    checked: CheckState | None


def list_backups(data_dir: Path, *, now: datetime | None = None) -> list[ListedBackup]:
    """在场的备份与记下的检查结果; 不看清理状态."""
    cache = _read_cache(data_dir)
    listed: list[ListedBackup] = []
    for backup in _scan(data_dir, now or datetime.now(UTC)):
        cached = _cached(cache, backup)
        state = None if cached is None else cached.result.state
        listed.append(ListedBackup(backup.item.db, backup.rel, backup.item.when, backup.item.size, state))
    return sorted(listed, key=lambda b: (b.database, -b.when.timestamp()))


def partial_backups(data_dir: Path) -> list[Path]:
    """(fork) 自己起名、没改成正式名的备份 (多半是写到一半程序被强杀), 数据目录顶层和 ``backups/``."""
    found: list[Path] = []
    for folder in (data_dir, data_dir / BACKUP_DIRNAME):
        with contextlib.suppress(FileNotFoundError):
            found += sorted(p for p in folder.iterdir() if _OWN_PART.fullmatch(p.name) and p.is_file())
    return found


def backup_usage(data_dir: Path) -> tuple[int, int]:
    """``(份数, 字节)``: 数据目录里全部备份, 回收文件夹里的也算."""
    sizes = [f.item.size for f in _scan(data_dir, datetime.now(UTC))]
    sizes += [item.size for item in backup_trash.listing(data_dir / BACKUP_DIRNAME)]
    return len(sizes), sum(sizes)


def _checked(
    data_dir: Path, found: list[_Found], now: datetime, stop: threading.Event | None
) -> dict[Path, CheckResult | None] | None:
    """每份备份的检查结果 (没变过的用记下的); 中途叫停返回 ``None``."""
    cache = _read_cache(data_dir)
    near = _neighbours(found)
    checks: dict[Path, CheckResult | None] = {}
    for backup in found:
        path = backup.item.path
        cached = _cached(cache, backup)
        check = None if cached is None else cached.result
        due = (
            cached is None
            or cached.result.state is CheckState.UNKNOWN
            or (
                cached.result.state is CheckState.OK
                and (cached.checked_at is None or now - cached.checked_at >= RECHECK_AGE)
            )
        )
        if not backup.recent:
            if (due or (check is not None and check.sha256 is None and path in near)) and (
                stop is not None and stop.is_set()
            ):
                return None
            if due:
                registered = manifest_path(path).is_file()
                check = check_backup(path, with_digest=registered or path in near)
                check = _against_manifest(path, check)
                _remember(data_dir, backup.rel, backup.signature, check, now)
            elif check is not None and check.state is CheckState.OK and check.sha256 is None and path in near:
                check = replace(check, sha256=digest_of(path))
                _remember(data_dir, backup.rel, backup.signature, check, cached.checked_at if cached else None)
        checks[path] = check
    return checks


def _sweep(
    data_dir: Path,
    plan: RetentionPlan,
    found: list[_Found],
    result: RetentionResult,
    now: datetime,
    stop: threading.Event | None,
) -> None:
    by_path = {f.item.path: f for f in found}
    for entry in plan.entries:
        # 只清核对通过的: 清的和留的同一个标准
        if entry.keep or entry.drop_reason is None or entry.checked is not CheckState.OK:
            continue
        if stop is not None and stop.is_set():
            result.skipped = "stopped"
            return
        same_db = [e for e in plan.entries if e.keep and e.item.db == entry.item.db]
        survivors = [by_path[e.item.path] for e in same_db if e.checked is CheckState.OK]
        if not survivors:
            continue
        kept = [KeptBackup(e.name, "unchecked" if e.checked is None else e.checked.value) for e in same_db]
        _move_out(data_dir, by_path[entry.item.path], entry.drop_reason, kept, result, now, survivors=survivors)


def _purge_trash(
    data_dir: Path,
    plan: RetentionPlan,
    found: list[_Found],
    lists: dict[str, Entries],
    ignore: dict[str, set[str]],
    result: RetentionResult,
    now: datetime,
    state: State,
    followed: _Followed,
) -> None:
    """真删回收文件夹里满 7 天的, 超上限时从最旧的删; 删之前核对里面每一份有的条目在留下的份里都有.

    封存的、有钉住 / 封存的备份找不到的库的不删, 也不算进上限; 用户自己移走的满 7 天照删.
    """
    root = data_dir / BACKUP_DIRNAME
    # 同一次移走的几份, 先删备份时间最旧的
    items = sorted(
        backup_trash.listing(root), key=lambda i: (i.moved_at, backup_stamp(i.path.name) or i.moved_at, i.folder.name)
    )
    databases, _ = _files(data_dir)
    blocked = {_database_of(Path(rel).name, databases) for rel in (*followed.missing_pins, *followed.missing_sealed)}

    def held(item: backup_trash.Trashed) -> bool:
        for path in item.mains:
            seal = state.sealed.get(path.relative_to(data_dir).as_posix())
            if marker_path(path).is_file() or (seal is not None and not seal.released):
                return True
            if path.name.endswith(".bak") and _database_of(path.name, databases) in blocked:
                return True
        return False

    released = {item.folder for item in items if (item.folder / backup_trash.RELEASED_FILE).is_file()}
    items = [item for item in items if not held(item)]
    total = sum(item.size for item in items if item.folder not in released)
    if not any(now >= item.purge_at for item in items) and total <= backup_trash.MAX_BYTES:
        return
    good = {e.name for e in plan.entries if e.checked is CheckState.OK}
    kept = [f for f in found if f.rel in good and _unchanged(f)]
    kept_lists = [(f.item.when, lists[f.rel]) for f in kept if f.rel in lists]
    removals = _removals(data_dir)

    def safe(item: backup_trash.Trashed, path: Path) -> bool:
        if not path.name.endswith(".bak"):
            return True  # 半成品、没主的旁文件
        db = _database_of(path.name, databases)
        if db not in {f.item.db for f in kept}:
            return False
        if db != _MAIN_DB:
            return True
        entries = load_entries(path)
        if entries is None:
            try:
                entries = read_entries(path)
            except OSError, sqlite3.Error:
                return False
        seen = backup_stamp(path.name) or item.moved_at
        name = path.relative_to(item.folder).as_posix()
        return not only_here(name, seen, entries, kept_lists, removals, ignore)

    for item in items:
        if item.folder in released:
            if now < item.purge_at:
                continue
        elif now < item.purge_at and total <= backup_trash.MAX_BYTES:
            continue
        elif not all(safe(item, path) for path in item.mains):
            result.warnings.append(RetentionWarning(WarningCode.TRASH_UNIQUE, item.file, at=item.purge_at))
            continue
        try:
            _append_log(
                data_dir,
                {
                    "event": "purged",
                    "time": datetime.now(UTC).isoformat(timespec="seconds"),
                    "file": item.file,
                    "size_bytes": item.size,
                    "moved_at": item.moved_at.isoformat(),
                },
            )
            backup_trash.erase(item)
        except OSError as exc:
            logger.warning("trashed backup not erased", file=item.file, error=str(exc))
            result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, item.file))
            continue
        if item.folder not in released:
            total -= item.size
        result.purged.append(item.file)
        logger.info("trashed backup erased", file=item.file, size_bytes=item.size)


def _stale(found: _Found, now: datetime) -> bool:
    return found.odd is None and not found.recent and now - max(found.item.when, found.mtime) >= STALE_PART_AGE


def _stale_parts(data_dir: Path, now: datetime) -> list[_Found]:
    """自己起名、满一天没改名的 ``.part``; 认文件的范围与备份相同."""
    databases, files = _files(data_dir)
    stale: list[_Found] = []
    for entry in files:
        match = _OWN_PART.fullmatch(entry.name)
        if match is None or match["db"] not in databases:
            continue
        part = _found(data_dir, Path(entry.path), match["db"], now)
        if part is not None and _stale(part, now):
            stale.append(part)
    return stale


def _orphan_sidecars(data_dir: Path, now: datetime) -> list[_Found]:
    """主文件已经不在的 ``<备份>.bak-wal`` / ``-shm``, 满一天. 正在用的库的 ``-wal`` / ``-shm`` 名字里没有 ``.bak``."""
    databases, files = _files(data_dir)
    orphans: list[_Found] = []
    for entry in files:
        for suffix in (*_SIDECARS, MANIFEST_SUFFIX, ENTRIES_SUFFIX):
            main = entry.name.removesuffix(suffix)
            if main == entry.name:
                continue
            db = _database_of(main, databases)
            path = Path(entry.path)
            if db is None or os.path.lexists(path.with_name(main)) or os.path.lexists(path.with_name(f"{main}.part")):
                continue
            side = _found(data_dir, path, db, now)
            if side is not None and _stale(side, now):
                orphans.append(side)
    return orphans


def _is_wal(path: Path) -> bool:
    """开头是 SQLite WAL 的标识; 不是的话里面没有数据库会收进去的东西. 读不了当作是."""
    try:
        with path.open("rb") as handle:
            return handle.read(4) in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
    except OSError:
        return True


def _rejoin_wal(data_dir: Path, wal: _Found) -> None:
    """主文件移走后 ``-wal`` 没跟上 (移到一半断电): 放回回收文件夹里主文件旁边. 找不到主文件就原地留着."""
    path = wal.item.path
    main = path.with_name(path.name.removesuffix("-wal")).relative_to(data_dir).as_posix()
    trash = data_dir / BACKUP_DIRNAME / backup_trash.TRASH_DIRNAME
    for folder in sorted(trash.glob("*"), reverse=True):
        if _regular(folder / main) is not None and not os.path.lexists(folder / f"{main}-wal"):
            try:
                backup_trash.move_in(data_dir, folder, f"{main}-wal", path)
            except OSError as exc:
                logger.warning("backup wal not rejoined", file=wal.rel, error=str(exc))
            return


def _settle_part(data_dir: Path, part: _Found, result: RetentionResult, now: datetime, *, paused: bool) -> None:
    """完好的半成品 (多半是改名时被别的程序占着) 改回正式名参加保留; 损坏的、写到一半的才移走."""
    path = part.item.path
    if not _unchanged(part):
        return
    if os.path.lexists(path.with_name(path.name + "-journal")):
        if not paused:
            _move_out(data_dir, part, DropReason.STALE_PART, [], result, now)  # 事务没提交: 没写完
        return
    check = check_backup(path, with_digest=False)
    if check.state is CheckState.BAD:
        if not paused:
            _move_out(data_dir, part, DropReason.STALE_PART, [], result, now)
        return
    if check.state is not CheckState.OK:
        code = WarningCode.UNCHECKABLE if check.state is CheckState.UNKNOWN else WarningCode.FAILED_CHECK
        result.warnings.append(RetentionWarning(code, part.rel))
        return
    target = path.with_name(path.name.removesuffix(".part"))
    if os.path.lexists(target):
        return
    try:
        replace_with_retry(path, target)
    except OSError as exc:
        logger.warning("backup part not renamed", file=part.rel, error=str(exc))
        result.warnings.append(RetentionWarning(WarningCode.UNCHECKABLE, part.rel))
        return
    logger.info("backup part restored", file=part.rel)


def _unchanged(backup: _Found) -> bool:
    return _signature(backup.item.path) == backup.signature


def _move_out(
    data_dir: Path,
    backup: _Found,
    reason: DropReason,
    kept: list[KeptBackup],
    result: RetentionResult,
    now: datetime,
    *,
    survivors: list[_Found] | None = None,
) -> None:
    """连同旁文件移进回收文件夹."""
    path = backup.item.path
    root = data_dir / BACKUP_DIRNAME
    # 移之前再看一眼: 要移的没变, 要留的至少还有一份原样在 (半成品没有「要留的」)
    if not _unchanged(backup) or (survivors is not None and not any(_unchanged(k) for k in survivors)):
        return
    try:
        folder = backup_trash.new_folder(root, now)
    except OSError as exc:
        logger.warning("backup delete failed", file=backup.rel, error=str(exc))
        result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel))
        return
    record = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "file": backup.rel,
        "size_bytes": backup.item.size,
        "reason": reason.value,
        "kept": [asdict(k) for k in kept],
        "moved_to": folder.relative_to(data_dir).as_posix(),
    }
    try:
        # 记录先落盘再移: 中途被强制结束也不会出现「移走了没记录」; 写不了记录就不移
        _append_log(data_dir, record)
    except OSError as exc:
        logger.warning("backup delete skipped, cannot write log", file=backup.rel, error=str(exc))
        backup_trash.remove_empty(folder)
        result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel))
        return
    try:
        backup_trash.move_in(data_dir, folder, backup.rel)
    except OSError as exc:
        backup_trash.remove_empty(folder)
        logger.warning("backup delete failed", file=backup.rel, error=str(exc))
        result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel))
        try:
            _append_log(data_dir, {"file": backup.rel, "failed": True, "error": str(exc)})
        except OSError:
            logger.warning("backup cleanup log not updated", file=backup.rel, exc_info=True)
        return
    for suffix in _PART_SIDECARS if reason is DropReason.STALE_PART else (*_SIDECARS, MANIFEST_SUFFIX, ENTRIES_SUFFIX):
        side = path.with_name(path.name + suffix)
        if _regular(side) is None:
            continue
        try:
            backup_trash.move_in(data_dir, folder, backup.rel + suffix)
        except OSError:
            result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel + suffix))
    result.deleted.append(path)
    result.freed_bytes += backup.item.size
    logger.info("database backup moved to trash", file=backup.rel, size_bytes=backup.item.size, reason=reason.value)


def _append_log(data_dir: Path, record: dict[str, Any]) -> None:
    append_line(data_dir / BACKUP_DIRNAME / LOG_FILE, record)


def _forget_missing(data_dir: Path) -> None:
    with _CACHE_LOCK:
        cache = _read_cache(data_dir)
        alive = {rel: entry for rel, entry in cache.items() if _regular(data_dir / rel) is not None}
        if len(alive) != len(cache):
            _write_cache(data_dir, alive)


def read_cleanup_log(data_dir: Path, *, limit: int = 20) -> list[CleanupRecord]:
    """最近的清理记录, 新的在前, 每个文件只列最后一条; 读不懂的行跳过. 删没删成以文件还在不在为准."""
    try:
        lines = (data_dir / BACKUP_DIRNAME / LOG_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    records: list[CleanupRecord] = []
    seen: set[str] = set()
    for line in reversed(lines):
        if len(records) >= limit:
            break
        try:
            raw = json.loads(line)
            if raw.get("failed") or raw.get("event") or str(raw["file"]) in seen:
                continue
            records.append(
                CleanupRecord(
                    time=datetime.fromisoformat(raw["time"]),
                    file=str(raw["file"]),
                    size_bytes=int(raw["size_bytes"]),
                    reason=DropReason(raw["reason"]),
                    kept=[KeptBackup(k["file"], k["check"]) for k in raw["kept"]],
                    deleted=not os.path.lexists(data_dir / str(raw["file"])),
                )
            )
            seen.add(str(raw["file"]))
        except ValueError, KeyError, TypeError, AttributeError:
            continue
    return records


# ==================== 后台执行 ====================


@dataclass(frozen=True)
class AutoSettings:
    policy: RetentionPolicy
    skip_reason: str | None = None
    """非空时自动清理整轮跳过 (已关闭); 手动清理不看它."""
    cleanup: bool = False
    """清理 (移走、删除) 开没开; 关着时手动的也不做, 只检查新增的备份."""


@dataclass(frozen=True)
class LastRun:
    """最近一次清理 (自动或手动) 的结果."""

    finished_at: datetime
    manual: bool
    deleted: int
    freed_bytes: int
    warnings: list[RetentionWarning]
    skipped: str | None = None
    """整轮没做完的原因: ``not_writable`` / ``backups_is_link`` / ``failed``."""
    detail: str = ""
    """``failed`` 时的原始报错."""


def _save_last_run(data_dir: Path, run: LastRun) -> None:
    """``backups/`` 写不了时只留内存里那份."""
    root = data_dir / BACKUP_DIRNAME
    if not root.is_dir() or _is_link_dir(root):
        return
    data = asdict(run)
    data["finished_at"] = run.finished_at.isoformat()
    for warning, raw in zip(run.warnings, data["warnings"], strict=True):
        raw["at"] = None if warning.at is None else warning.at.isoformat()
    try:
        write_json(root / LAST_RUN_FILE, data)
    except OSError:
        logger.warning("backup cleanup result not saved", exc_info=True)


def _load_last_run(data_dir: Path) -> LastRun | None:
    try:
        raw = json.loads((data_dir / BACKUP_DIRNAME / LAST_RUN_FILE).read_text(encoding="utf-8"))
        warnings = [
            RetentionWarning(
                WarningCode(w["code"]),
                str(w["target"]),
                str(w["table"]),
                int(w["before"]),
                int(w["after"]),
                None if w["at"] is None else datetime.fromisoformat(w["at"]),
                int(w.get("recorded", 0)),
            )
            for w in raw["warnings"]
        ]
        return LastRun(
            finished_at=datetime.fromisoformat(raw["finished_at"]),
            manual=bool(raw["manual"]),
            deleted=int(raw["deleted"]),
            freed_bytes=int(raw["freed_bytes"]),
            warnings=warnings,
            skipped=None if raw["skipped"] is None else str(raw["skipped"]),
            detail=str(raw["detail"]),
        )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None


class CleanupRunner:
    """在后台线程里跑清理 (自动的与手动的); 跑着的时候再请求, 结束后补跑一次.

    ``hold_auto`` 时自动清理的请求先不理, 直到 ``release``; 手动的照做.
    """

    def __init__(self, data_dir: Path, settings: Callable[[], AutoSettings], *, hold_auto: bool = False) -> None:
        self.data_dir = data_dir
        self._settings = settings
        self._lock = threading.Lock()
        self._pending = False
        self._manual = False
        self._held = hold_auto
        self._last_run = _load_last_run(data_dir)
        self._listener: Callable[[LastRun], None] | None = None
        self._running = False
        self._idle = threading.Event()
        self._idle.set()
        self._stop = threading.Event()

    def covers(self, db_path: Path) -> bool:
        return db_path.parent.absolute() == self.data_dir.absolute()

    @property
    def running(self) -> bool:
        return not self._idle.is_set()

    @property
    def last_run(self) -> LastRun | None:
        """跑着手动清理时为 ``None``."""
        return self._last_run

    def listen(self, listener: Callable[[LastRun], None]) -> None:
        """每次清理完调一次 (在清理线程里); 已有上次结果的立即调一次."""
        self._listener = listener
        if self._last_run is not None:
            listener(self._last_run)

    def release(self) -> None:
        self._held = False

    def note_new_backup(self, backup: Path, check: CheckResult) -> None:
        """记下刚做完时的检查结果; 备份不在数据目录里的忽略."""
        signature = _signature(backup)
        if signature is None:
            return
        try:
            rel = backup.absolute().relative_to(self.data_dir.absolute()).as_posix()
        except ValueError:
            return
        _remember(self.data_dir, rel, signature, check, datetime.now(UTC))

    def request(self, *, manual: bool = False) -> None:
        with self._lock:
            if self._stop.is_set() or (self._held and not manual):
                return
            self._pending = True
            if manual:
                self._manual = True
                self._last_run = None
            if self._running:
                return
            self._running = True
            self._idle.clear()
        threading.Thread(target=self._run, name="backup-cleanup", daemon=True).start()

    def _run(self) -> None:
        while True:
            with self._lock:
                if not self._pending or self._stop.is_set():
                    self._running = False
                    self._idle.set()
                    return
                self._pending = False
                manual, self._manual = self._manual, False
            detail = ""
            try:
                settings = self._settings()
                if not settings.cleanup:
                    check_backups(self.data_dir, stop=self._stop)
                    continue
                if settings.skip_reason is not None and not manual:
                    logger.info("backup cleanup skipped", reason=settings.skip_reason)
                    continue
                result = apply_retention(self.data_dir, settings.policy, stop=self._stop)
            except Exception as exc:
                logger.warning("backup cleanup failed", exc_info=True)
                result = RetentionResult(skipped="failed")
                detail = f"{type(exc).__name__}: {exc}"
            if result.skipped != "stopped":
                self._record(result, manual, detail)

    def _record(self, result: RetentionResult, manual: bool, detail: str) -> None:
        run = LastRun(
            finished_at=datetime.now(UTC),
            manual=manual,
            deleted=len(result.deleted),
            freed_bytes=result.freed_bytes,
            warnings=result.warnings,
            skipped=result.skipped,
            detail=detail,
        )
        self._last_run = run
        _save_last_run(self.data_dir, run)
        if self._listener is not None:
            try:
                self._listener(run)
            except Exception:
                logger.warning("backup cleanup report failed", exc_info=True)

    def wait(self, timeout: float) -> bool:
        return self._idle.wait(timeout)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._idle.wait(timeout)


class _Holder:
    runner: CleanupRunner | None = None


def set_cleanup_runner(runner: CleanupRunner | None) -> None:
    """启动时登记; 没登记时做备份不触发任何删除."""
    _Holder.runner = runner


def get_cleanup_runner() -> CleanupRunner | None:
    return _Holder.runner
