"""(fork) 数据库备份分层保留.

认得的备份: 数据目录顶层与 ``backups/`` 下任意深度的 ``<库名>.db.<说明>.bak``, 库名是数据目录里现有的库文件;
``-wal`` / ``-shm`` 跟主文件一起计大小、一起删. 其它文件一律不碰, 符号链接与目录联接不跟随.

每个库各算各的, 满足任一层就留: 最近 ``keep_last`` 份; 最近 ``keep_days`` 个有备份的日子每天最后一份;
最近 ``keep_weeks`` 个有备份的星期 (周一起算) 每周最后一份; 日子与星期按本地时区.

相隔不到 10 分钟且内容完全相同 (SHA-256) 的几份算同一份.

删除前的保险: 只有核对通过的备份参与分层. 核对 = ``PRAGMA quick_check`` 通过, 且正在用的同名库里有数据的表,
在备份里不是空的、行数不少于一半 (备份里还没有的表不算坏, 记下来). 一个库没有任何一份通过时, 这个库一份都不删;
没通过的与做完不到 10 分钟的不删; 每删一份记一行 ``backups/cleanup-log.jsonl``.
自己崩溃残留、满一天的 ``.part`` 也在这里删.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

import structlog

from ..utils.path import is_name_surrogate_dir

logger = structlog.get_logger()

BACKUP_DIRNAME = "backups"
VERIFIED_FILE = "verified.json"
LOG_FILE = "cleanup-log.jsonl"

RECENT_WINDOW = timedelta(minutes=10)
"""相隔不到这么久且内容相同的几份算同一份; 做完不到这么久的不删."""
STALE_PART_AGE = timedelta(days=1)
"""``.part`` 放这么久还在, 就是写它的进程已经没了."""

_GIB = 1024**3
_SIDECARS = ("-wal", "-shm")
_NAME = re.compile(r"(?P<db>[^\\/]+?\.db)\..+\.bak")
_OWN_PART = re.compile(r"(?P<db>[^\\/]+?\.db)\.pre-migrate-.+-\d{8}T\d{12}Z\.bak\.part")
"""只认 ``backup_sqlite_database`` 自己起名的半成品."""
_STAMP = re.compile(r"(\d{8})T(\d{4}(?:\d{2})?)\d*Z")
_SQLITE_MAGIC = b"SQLite format 3\x00"

_APPLY_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class RetentionPolicy:
    keep_last: int = 3
    keep_days: int = 4
    keep_weeks: int = 3
    max_total_gb: float = 20.0
    """全部库的备份合计上限; 0 表示不限."""


@dataclass(frozen=True)
class BackupItem:
    db: str
    path: Path
    when: datetime
    size: int
    """主文件与 ``-wal`` / ``-shm`` 合计."""
    digest: str | None = None
    """内容指纹; ``None`` (还没算过) 时不和任何一份合并."""


class KeepReason(StrEnum):
    LATEST = "latest"
    DAILY = "daily"
    WEEKLY = "weekly"
    RECENT = "recent"
    FAILED_CHECK = "failed_check"
    NO_VERIFIED = "no_verified"


class DropReason(StrEnum):
    EXPIRED = "expired"
    DUPLICATE = "duplicate"
    OVER_LIMIT = "over_limit"
    STALE_PART = "stale_part"


class CheckState(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    """能打开, 但里面没有任何表."""
    MISMATCH = "mismatch"
    """能打开, 但和正在用的库比, 有表是空的或行数不到一半."""
    BAD = "bad"
    UNKNOWN = "unknown"
    """这次没能检查 (被占用、读不开); 不记缓存."""


class WarningCode(StrEnum):
    NO_VERIFIED = "no_verified"
    FAILED_CHECK = "failed_check"
    OVER_LIMIT = "over_limit"
    DELETE_FAILED = "delete_failed"
    LIVE_UNREADABLE = "live_unreadable"
    """正在用的库读不到或没有数据, 没法核对."""


@dataclass(frozen=True)
class RetentionWarning:
    code: WarningCode
    target: str


@dataclass
class Selection:
    keep: dict[Path, list[KeepReason]] = field(default_factory=dict)
    drop: dict[Path, DropReason] = field(default_factory=dict)
    over_limit: bool = False
    """减到只剩各库最近几份仍超过总量上限."""


def select_keep(items: Sequence[BackupItem], policy: RetentionPolicy, tz: tzinfo | None = None) -> Selection:
    """纯计算: 哪些留、为什么, 哪些删、为什么. ``tz`` 为 ``None`` 时用系统本地时区."""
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
            if last is not None and last - item.when < RECENT_WINDOW:
                selection.drop[item.path] = DropReason.DUPLICATE
                continue
            if item.digest is not None:
                newest[item.digest] = item.when
            unique.append(item)

        reasons: dict[Path, list[KeepReason]] = {}
        for item in unique[: policy.keep_last]:
            reasons.setdefault(item.path, []).append(KeepReason.LATEST)
        tiers: list[tuple[KeepReason, int, Callable[[datetime], object]]] = [
            (KeepReason.DAILY, policy.keep_days, lambda w: w.date()),
            (KeepReason.WEEKLY, policy.keep_weeks, lambda w: w.isocalendar()[:2]),
        ]
        for reason, count, bucket in tiers:
            seen: set[object] = set()
            for item in unique:
                key = bucket(item.when.astimezone(tz))
                if key in seen:
                    continue
                if len(seen) >= count:
                    break
                seen.add(key)
                reasons.setdefault(item.path, []).append(reason)
        for item in unique:
            if item.path in reasons:
                selection.keep[item.path] = reasons[item.path]
            else:
                selection.drop[item.path] = DropReason.EXPIRED

    if policy.max_total_gb > 0:
        limit = policy.max_total_gb * _GIB
        kept = [i for i in items if i.path in selection.keep]
        total = sum(i.size for i in kept)
        for item in sorted(kept, key=lambda i: (i.when, str(i.path))):
            if total <= limit:
                break
            if KeepReason.LATEST in selection.keep[item.path]:
                continue
            del selection.keep[item.path]
            selection.drop[item.path] = DropReason.OVER_LIMIT
            total -= item.size
        selection.over_limit = total > limit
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


def _found(data_dir: Path, path: Path, db: str) -> _Found | None:
    st = _regular(path)
    signature = _signature(path)
    if st is None or signature is None:
        return None
    size = st.st_size
    for suffix in _SIDECARS:
        side = _regular(path.with_name(path.name + suffix))
        size += side.st_size if side is not None else 0
    mtime = datetime.fromtimestamp(st.st_mtime, UTC)
    item = BackupItem(db=db, path=path, when=backup_stamp(path.name) or mtime, size=size)
    return _Found(item=item, rel=path.relative_to(data_dir).as_posix(), mtime=mtime, signature=signature)


def _entries(directory: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as entries:
            return sorted(entries, key=lambda e: e.name)
    except OSError:
        return []


def _files(data_dir: Path) -> tuple[set[str], list[os.DirEntry[str]]]:
    """``(现有库名, 数据目录顶层与 backups/ 下的文件)``; 不进链接目录."""
    top = _entries(data_dir)
    databases = {e.name for e in top if e.name.endswith(".db") and e.is_file()}
    files = list(top)
    root = data_dir / BACKUP_DIRNAME
    stack = [root] if root.is_dir() and not (root.is_symlink() or is_name_surrogate_dir(root)) else []
    while stack:
        for entry in _entries(stack.pop()):
            if entry.is_dir(follow_symlinks=False):
                if not (entry.is_junction() or is_name_surrogate_dir(Path(entry.path))):
                    stack.append(Path(entry.path))
            else:
                files.append(entry)
    return databases, files


def _scan(data_dir: Path) -> list[_Found]:
    databases, files = _files(data_dir)
    found: list[_Found] = []
    for entry in files:
        match = _NAME.fullmatch(entry.name)
        if match is None or match["db"] not in databases:
            continue
        backup = _found(data_dir, Path(entry.path), match["db"])
        if backup is not None:
            found.append(backup)
    return found


def _sqlite_uri(path: Path) -> str:
    posix = path.absolute().as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return f"file://{quote(posix, safe='/:')}?mode=ro"


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """每张普通表的行数; 虚拟表与它的影子表不算 (行数随内部合并变动, 有的模块这里也打不开)."""
    names = [
        row[0]
        for row in conn.execute("SELECT name FROM pragma_table_list WHERE schema = 'main' AND type = 'table'")
        if not row[0].startswith("sqlite_")
    ]
    counts: dict[str, int] = {}
    for name in names:
        quoted = name.replace('"', '""')
        counts[name] = conn.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]
    return counts


def live_table_counts(db_path: Path) -> dict[str, int] | None:
    """正在用的库里有数据的表与行数; 读不到或一行数据都没有返回 ``None`` (没法核对)."""
    try:
        conn = sqlite3.connect(_sqlite_uri(db_path), uri=True)
        try:
            counts = _row_counts(conn)
        finally:
            conn.close()
    except OSError, sqlite3.Error:
        return None
    return {name: count for name, count in counts.items() if count > 0} or None


@dataclass(frozen=True)
class CheckResult:
    state: CheckState
    sha256: str | None = None
    rows: dict[str, int] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    """正在用的库里有数据、备份里还没有的表."""
    short: list[str] = field(default_factory=list)
    """备份里是空的或行数不到正在用的一半的表."""


def compare_rows(rows: dict[str, int], live: dict[str, int]) -> tuple[bool, list[str], list[str]]:
    """``(是否对得上, 备份里没有的表, 行数不够的表)``. 一张共有的表都没有也算对不上."""
    missing = sorted(name for name in live if name not in rows)
    short = sorted(name for name, count in live.items() if name in rows and rows[name] * 2 < count)
    matched = not short and (not live or len(missing) < len(live))
    return matched, missing, short


def _digest(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def check_backup(path: Path, live: dict[str, int] | None) -> CheckResult:
    """只读打开, 跑 ``PRAGMA quick_check``、数各表行数并和 ``live`` 比, 顺手算指纹.

    没有 ``-wal`` 时按不可变文件打开, 不在旁边生成任何文件. ``live`` 为 ``None`` 时不比行数.
    """
    try:
        with path.open("rb") as handle:
            if handle.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
                return CheckResult(CheckState.BAD)
        wal = path.with_name(path.name + "-wal")
        stat_result = _regular(wal)
        has_wal = stat_result is not None and stat_result.st_size > 0
        conn = sqlite3.connect(_sqlite_uri(path) + ("" if has_wal else "&immutable=1"), uri=True)
        try:
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                return CheckResult(CheckState.BAD)
            rows = _row_counts(conn)
        finally:
            conn.close()
        sha256 = _digest([path, wal] if has_wal else [path])
    except OSError, sqlite3.OperationalError:
        return CheckResult(CheckState.UNKNOWN)
    except sqlite3.DatabaseError:
        return CheckResult(CheckState.BAD)
    matched, missing, short = compare_rows(rows, live or {})
    state = CheckState.EMPTY if not rows else CheckState.OK if matched else CheckState.MISMATCH
    return CheckResult(state, sha256=sha256, rows=rows, missing=missing, short=short)


def _read_cache(data_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((data_dir / BACKUP_DIRNAME / VERIFIED_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(data_dir: Path, cache: dict[str, Any]) -> None:
    folder = data_dir / BACKUP_DIRNAME
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{VERIFIED_FILE}.tmp"
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(folder / VERIFIED_FILE)


def _cached(cache: dict[str, Any], found: _Found) -> CheckResult | None:
    entry = cache.get(found.rel)
    if not isinstance(entry, dict) or entry.get("signature") != found.signature:
        return None
    try:
        return CheckResult(
            state=CheckState(entry["state"]),
            sha256=entry["sha256"],
            rows=dict(entry["rows"]),
            missing=list(entry["missing"]),
            short=list(entry["short"]),
        )
    except KeyError, TypeError, ValueError:
        return None


def _remember(data_dir: Path, rel: str, signature: list[int], result: CheckResult) -> None:
    with _CACHE_LOCK:
        cache = _read_cache(data_dir)
        cache[rel] = {"signature": signature, **asdict(result)}
        _write_cache(data_dir, cache)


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
    missing_tables: list[str]
    short_tables: list[str]


@dataclass
class RetentionPlan:
    entries: list[PlanEntry]
    warnings: list[RetentionWarning]
    over_limit: bool


def _plan(
    found: list[_Found],
    checks: dict[Path, CheckResult | None],
    policy: RetentionPolicy,
    now: datetime,
    tz: tzinfo | None,
) -> RetentionPlan:
    young = {f.item.path for f in found if now - max(f.item.when, f.mtime) < RECENT_WINDOW}
    good: list[BackupItem] = []
    for backup in found:
        check = checks[backup.item.path]
        if check is not None and check.state is CheckState.OK:
            good.append(replace(backup.item, digest=check.sha256))
        # 还没检查过的: 试算时先当作可用; 刚做的可能还没写完, 不占名额
        elif check is None and backup.item.path not in young:
            good.append(backup.item)
    selection = select_keep(good, policy, tz)
    verified_dbs = {item.db for item in good}

    warnings: list[RetentionWarning] = []
    entries: list[PlanEntry] = []
    for backup in sorted(found, key=lambda f: (f.item.db, -f.item.when.timestamp(), f.rel)):
        path = backup.item.path
        check = checks[path]
        state = None if check is None else check.state
        reasons = list(selection.keep.get(path, []))
        drop = selection.drop.get(path)
        if state not in (None, CheckState.OK):
            reasons.append(KeepReason.FAILED_CHECK)
            warnings.append(RetentionWarning(WarningCode.FAILED_CHECK, backup.rel))
        if path in young:
            reasons.append(KeepReason.RECENT)
        if backup.item.db not in verified_dbs:
            reasons.append(KeepReason.NO_VERIFIED)
        keep = bool(reasons)
        entries.append(
            PlanEntry(
                item=backup.item,
                name=backup.rel,
                keep=keep,
                reasons=reasons,
                drop_reason=None if keep else drop,
                checked=state,
                missing_tables=[] if check is None else check.missing,
                short_tables=[] if check is None else check.short,
            )
        )
    warnings.extend(
        RetentionWarning(WarningCode.NO_VERIFIED, db) for db in sorted({f.item.db for f in found} - verified_dbs)
    )
    if selection.over_limit:
        warnings.append(RetentionWarning(WarningCode.OVER_LIMIT, f"{policy.max_total_gb:g} GB"))
    return RetentionPlan(entries=entries, warnings=warnings, over_limit=selection.over_limit)


def plan_retention(
    data_dir: Path, policy: RetentionPolicy, *, now: datetime | None = None, tz: tzinfo | None = None
) -> RetentionPlan:
    """只算不删、不读备份内容; 检查结果取自缓存."""
    found = _scan(data_dir)
    cache = _read_cache(data_dir)
    checks = {f.item.path: _cached(cache, f) for f in found}
    return _plan(found, checks, policy, now or datetime.now(UTC), tz)


@dataclass(frozen=True)
class KeptBackup:
    """删某一份时同一个库留下的备份与它的核对结果."""

    file: str
    check: str
    missing_tables: list[str]


@dataclass(frozen=True)
class CleanupRecord:
    time: datetime
    file: str
    size_bytes: int
    reason: DropReason
    kept: list[KeptBackup]


@dataclass
class RetentionResult:
    deleted: list[Path] = field(default_factory=list)
    freed_bytes: int = 0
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
    """核对没查过的备份, 按规则删除过期的, 清掉崩溃残留的半成品. 同一进程内串行."""
    with _APPLY_LOCK:
        found = _scan(data_dir)
        now = now or datetime.now(UTC)
        parts = _stale_parts(data_dir, now)
        if not found and not parts:
            return RetentionResult()
        if not _writable(data_dir / BACKUP_DIRNAME):
            logger.warning("backup cleanup skipped", reason="not_writable", data_dir=str(data_dir))
            return RetentionResult(skipped="not_writable")
        result = RetentionResult()
        for part in parts:
            if _unchanged(part):
                _delete(data_dir, part, DropReason.STALE_PART, [], result)

        live = {db: live_table_counts(data_dir / db) for db in sorted({f.item.db for f in found})}
        cache = _read_cache(data_dir)
        checks: dict[Path, CheckResult | None] = {}
        for backup in found:
            check = _cached(cache, backup)
            counts = live[backup.item.db]
            if check is None and now - max(backup.item.when, backup.mtime) >= RECENT_WINDOW:
                if stop is not None and stop.is_set():
                    result.skipped = "stopped"
                    return result
                if counts is None:
                    check = CheckResult(CheckState.UNKNOWN)
                else:
                    check = check_backup(backup.item.path, counts)
                    if check.state is not CheckState.UNKNOWN:
                        _remember(data_dir, backup.rel, backup.signature, check)
            checks[backup.item.path] = check

        plan = _plan(found, checks, policy, now, tz)
        result.warnings.extend(plan.warnings)
        by_path = {f.item.path: f for f in found}
        current: dict[str, list[_Found]] = {}
        for db, counts in live.items():
            if counts is None:
                result.warnings.append(RetentionWarning(WarningCode.LIVE_UNREADABLE, db))
                continue
            # 留下的里面, 至少要有一份和「现在」的库还对得上 (用记下的行数比, 不重读备份)
            current[db] = []
            for entry in plan.entries:
                check = checks[entry.item.path]
                if not entry.keep or entry.item.db != db or check is None or check.state is not CheckState.OK:
                    continue
                if compare_rows(check.rows, counts)[0]:
                    current[db].append(by_path[entry.item.path])
            if not current[db] and RetentionWarning(WarningCode.NO_VERIFIED, db) not in result.warnings:
                result.warnings.append(RetentionWarning(WarningCode.NO_VERIFIED, db))

        for entry in plan.entries:
            # 只删核对通过的: 删的和留的同一个标准
            if entry.keep or entry.drop_reason is None or entry.checked is not CheckState.OK:
                continue
            if stop is not None and stop.is_set():
                break
            survivors = current.get(entry.item.db)
            if not survivors:
                continue
            kept = [
                KeptBackup(e.name, "unchecked" if e.checked is None else e.checked.value, e.missing_tables)
                for e in plan.entries
                if e.keep and e.item.db == entry.item.db
            ]
            _delete(data_dir, by_path[entry.item.path], entry.drop_reason, kept, result, survivors=survivors)
        for warning in result.warnings:
            logger.warning("backup cleanup warning", code=warning.code.value, target=warning.target)
        _forget_missing(data_dir)
        return result


def _stale_parts(data_dir: Path, now: datetime) -> list[_Found]:
    """自己起名、满一天没改名的 ``.part``; 认文件的范围与备份相同."""
    databases, files = _files(data_dir)
    stale: list[_Found] = []
    for entry in files:
        match = _OWN_PART.fullmatch(entry.name)
        if match is None or match["db"] not in databases:
            continue
        part = _found(data_dir, Path(entry.path), match["db"])
        if part is not None and now - max(part.item.when, part.mtime) >= STALE_PART_AGE:
            stale.append(part)
    return stale


def _unchanged(backup: _Found) -> bool:
    return _signature(backup.item.path) == backup.signature


def _delete(
    data_dir: Path,
    backup: _Found,
    reason: DropReason,
    kept: list[KeptBackup],
    result: RetentionResult,
    *,
    survivors: list[_Found] | None = None,
) -> None:
    path = backup.item.path
    # 删之前再看一眼: 要删的没变, 要留的至少还有一份原样在 (半成品没有「要留的」)
    if not _unchanged(backup) or (survivors is not None and not any(_unchanged(k) for k in survivors)):
        return
    try:
        # 先打开记录文件: 写不了记录就不删
        with (data_dir / BACKUP_DIRNAME / LOG_FILE).open("a", encoding="utf-8") as log:
            path.unlink()
            freed = backup.item.size
            for suffix in _SIDECARS:
                side = path.with_name(path.name + suffix)
                if _regular(side) is None:
                    continue
                try:
                    side.unlink()
                except OSError:
                    result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel + suffix))
            record = {
                "time": datetime.now(UTC).isoformat(timespec="seconds"),
                "file": backup.rel,
                "size_bytes": freed,
                "reason": reason.value,
                "kept": [asdict(k) for k in kept],
            }
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("backup delete failed", file=backup.rel, error=str(exc))
        result.warnings.append(RetentionWarning(WarningCode.DELETE_FAILED, backup.rel))
        return
    result.deleted.append(path)
    result.freed_bytes += freed
    logger.info("database backup deleted", file=backup.rel, size_bytes=freed, reason=reason.value)


def _forget_missing(data_dir: Path) -> None:
    with _CACHE_LOCK:
        cache = _read_cache(data_dir)
        alive = {rel: entry for rel, entry in cache.items() if (data_dir / rel).is_file()}
        if len(alive) != len(cache):
            _write_cache(data_dir, alive)


def read_cleanup_log(data_dir: Path, *, limit: int = 20) -> list[CleanupRecord]:
    """最近的清理记录, 新的在前; 读不懂的行跳过."""
    try:
        lines = (data_dir / BACKUP_DIRNAME / LOG_FILE).read_text(encoding="utf-8").splitlines()
    except OSError, ValueError:
        return []
    records: list[CleanupRecord] = []
    for line in reversed(lines):
        if len(records) >= limit:
            break
        try:
            raw = json.loads(line)
            records.append(
                CleanupRecord(
                    time=datetime.fromisoformat(raw["time"]),
                    file=str(raw["file"]),
                    size_bytes=int(raw["size_bytes"]),
                    reason=DropReason(raw["reason"]),
                    kept=[KeptBackup(**k) for k in raw["kept"]],
                )
            )
        except ValueError, KeyError, TypeError:
            continue
    return records


# ==================== 后台执行 ====================


@dataclass(frozen=True)
class AutoSettings:
    policy: RetentionPolicy
    skip_reason: str | None = None
    """非空时自动清理整轮跳过 (已关闭); 手动清理不看它."""


@dataclass(frozen=True)
class ManualRun:
    """最近一次手动清理的结果."""

    finished_at: datetime
    result: RetentionResult


class CleanupRunner:
    """在后台线程里跑清理 (自动的与手动的); 跑着的时候再请求, 结束后补跑一次."""

    def __init__(self, data_dir: Path, settings: Callable[[], AutoSettings]) -> None:
        self.data_dir = data_dir
        self._settings = settings
        self._lock = threading.Lock()
        self._pending = False
        self._manual = False
        self._last_manual: ManualRun | None = None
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
    def last_manual(self) -> ManualRun | None:
        return self._last_manual

    def note_new_backup(self, backup: Path, check: CheckResult) -> None:
        """记下刚做完时的检查结果; 备份不在数据目录里的忽略."""
        signature = _signature(backup)
        if signature is None:
            return
        try:
            rel = backup.absolute().relative_to(self.data_dir.absolute()).as_posix()
            _remember(self.data_dir, rel, signature, check)
        except ValueError, OSError:
            logger.warning("backup check result not saved", backup=str(backup), exc_info=True)

    def request(self, *, manual: bool = False) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._pending = True
            if manual:
                self._manual = True
                self._last_manual = None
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
            result = RetentionResult(skipped="failed")
            try:
                settings = self._settings()
                if settings.skip_reason is not None and not manual:
                    logger.info("backup cleanup skipped", reason=settings.skip_reason)
                    continue
                result = apply_retention(self.data_dir, settings.policy, stop=self._stop)
            except Exception:
                logger.warning("backup cleanup failed", exc_info=True)
            if manual:
                self._last_manual = ManualRun(datetime.now(UTC), result)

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
