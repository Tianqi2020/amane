"""(fork) 每天一次的主库备份: 主库没变化就不做; 有任务在跑时顺延, 但主库最多 3 天没有新备份.

数据目录顶层其它不大的库 (``sources.db`` 等) 同样每天一份 (``daily_backup_others``); 超过大小上限的只在升级结构前备份
(``amane/store_backup.py``).

失败抛给调用方告警, 下一轮再试.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog

from ..utils.path import is_name_surrogate_dir
from .backup_files import write_json
from .backup_retention import (
    BackupItem,
    KeepReason,
    RetentionPolicy,
    backup_stamp,
    manifest_path,
    select_keep,
    shrunk_tables,
)
from .backup_seal import PIN_SUFFIX, SEAL_SUFFIX
from .sqlite_migrate import BACKUP_DIRNAME, BackupSpaceError, backup_sqlite_database

STATE_FILE = "daily.json"
OTHERS_STATE_FILE = "daily-others.json"
EVERY = timedelta(hours=24)
MAX_WAIT = timedelta(days=3)
"""任务一直在跑时最多等这么久: 在线备份不妨碍它们."""
_LABEL = "daily"

logger = structlog.get_logger(__name__)


def _signature(database: Path) -> list[int]:
    found: list[int] = []
    for path in (database, database.with_name(database.name + "-wal")):
        try:
            stat = path.stat()
            found += [stat.st_size, stat.st_mtime_ns]
        except FileNotFoundError:
            found += [0, 0]
    return found


def _newest(root: Path, pattern: str, now: datetime) -> datetime | None:
    stamps = [at for path in root.glob(pattern) if (at := backup_stamp(path.name)) is not None and at <= now]
    return max(stamps, default=None)


def last_daily_backup(data_dir: Path, *, now: datetime | None = None) -> datetime | None:
    """(Q619) 最近一份主库每日备份的时刻; 没有或目录读不了时为空."""
    now = now or datetime.now(UTC)
    try:
        return _newest(data_dir / BACKUP_DIRNAME, f"amane.db.pre-migrate-{_LABEL}-*.bak", now)
    except OSError:
        return None


def backups_dir_problem(data_dir: Path) -> Path | None:
    """(Q619) ``backups`` 在而用不了 (不是文件夹、读不了) 时返回它."""
    root = data_dir / BACKUP_DIRNAME
    try:
        next(root.iterdir(), None)
    except FileNotFoundError:
        return None
    except OSError:
        return root
    return None


def daily_backup(data_dir: Path, *, busy: bool, now: datetime | None = None) -> str:
    """返回 ``made`` / ``not_due`` / ``unchanged`` / ``busy``."""
    now = now or datetime.now(UTC)
    database = data_dir / "amane.db"
    root = data_dir / BACKUP_DIRNAME
    signature: list[int] | None = None
    # 以备份文件为准: 记录写不进时也不会每半小时多做一份
    last = _newest(root, f"{database.name}.pre-migrate-{_LABEL}-*.bak", now)
    try:
        saved = json.loads((root / STATE_FILE).read_text(encoding="utf-8"))
        noted, signature = datetime.fromisoformat(saved["time"]).astimezone(UTC), saved["signature"]
        if noted <= now:
            last = noted if last is None else max(last, noted)
    except OSError, ValueError, KeyError, TypeError:
        pass
    if last is not None and now - last < EVERY:
        return "not_due"
    before = _signature(database)
    if signature == before:
        return "unchanged"
    if busy:
        any_backup = _newest(root, f"{database.name}.*.bak", now)
        if any_backup is not None and now - any_backup < MAX_WAIT:
            return "busy"
    if backup_sqlite_database(database, dest_dir=root, label=_LABEL) is None:
        return "unchanged"
    try:
        # 签名取备份开始前的: 备份期间又有改动的, 下一次还会再做
        write_json(root / STATE_FILE, {"time": now.isoformat(), "signature": before})
    except OSError:
        logger.warning("daily backup state not saved", exc_info=True)
    return "made"


def _rows(backup: Path) -> dict[str, int] | None:
    try:
        rows = json.loads(manifest_path(backup).read_text(encoding="utf-8"))["rows"]
        return {str(k): int(v) for k, v in rows.items()}
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _tiered_keepers(root: Path, policy: RetentionPolicy) -> set[Path]:
    """``ALWAYS_DAILY`` 的每日备份按主库同一套分层保留该留哪些; 超总量时这几个库先减, 各库只留最近 ``keep_last`` 份."""
    items = [
        BackupItem(db=name, path=path, when=at, size=_size(path))
        for name in ALWAYS_DAILY
        for path in root.glob(f"{name}.pre-migrate-{_LABEL}-*.bak")
        if (at := backup_stamp(path.name)) is not None
    ]
    mine = {item.path for item in items}
    other = sum(_size(path) for path in root.glob("*.bak") if path not in mine)
    selection = select_keep(items, policy, other_bytes=other)
    if not selection.over_limit:
        return set(selection.keep)
    # 超限在 ``select_keep`` 里只拿 ``items`` 自己的量去减, 别的备份顶超时要在这里减
    return {p for p, why in selection.keep.items() if KeepReason.LATEST in why or KeepReason.BEFORE_DROP in why}


def _prune(root: Path, name: str, keep: int, keepers: set[Path] | None = None) -> None:
    """只留 ``name`` 最近 ``keep`` 份每日备份 (给了 ``keepers`` 就按它留), 更早的直接删除; 升级前等别的备份不碰, 钉住 / 封存的不删.

    名字里的时间晚于现在的 (时钟往回调过) 不删、也不占名额. ``backups`` 是链接时什么都不动.

    最新一份没通过检查, 或它的行数比哪份旧的少一半以上 (多半是库坏了或被清空), 一份都不删.
    """
    if root.is_symlink() or is_name_surrogate_dir(root):
        return
    now = datetime.now(UTC)  # 取这一刻的: 刚做的那份比调用方的 ``now`` 晚
    # 按名字排: 名字只差定长的时刻 (到微秒); ``backup_stamp`` 只到秒
    found = sorted(
        (
            p
            for p in root.glob(f"{name}.pre-migrate-{_LABEL}-*.bak")
            if (at := backup_stamp(p.name)) is not None and at <= now
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    if not found or (keepers is None and len(found) <= keep):
        return
    newest = _rows(found[0])
    if newest is None or any(shrunk_tables(name, _rows(old) or {}, newest) for old in found[1:]):
        logger.warning("old daily backups kept: newest one is unverified or much smaller", database=name)
        return
    for old in found[keep:] if keepers is None else [p for p in found if p not in keepers]:
        if any(old.with_name(old.name + suffix).exists() for suffix in (PIN_SUFFIX, SEAL_SUFFIX)):
            continue
        for suffix in ("", "-wal", "-shm", ".json"):
            old.with_name(old.name + suffix).unlink(missing_ok=True)
        logger.info("old daily backup removed", database=name, backup=old.name)


ALWAYS_DAILY = ("translations.db", "compilations.db", "sound_prints.db")
"""不受大小上限管、默认就每天备份的库: 里面的东西重做不出来或很费事."""


def daily_backup_others(
    data_dir: Path,
    *,
    busy: bool,
    max_bytes: int,
    keep: int,
    now: datetime | None = None,
    policy: RetentionPolicy | None = None,
) -> dict[str, str]:
    """主库以外每个库的每日备份; 返回 ``{库名: made / not_due / unchanged / busy / too_large}``.

    ``max_bytes``: 比这大的库不做 (0 = 只做 ``ALWAYS_DAILY``). ``keep``: 每个库留最近几份每日备份 (0 = 不删).
    ``keep`` 为 0 且给了 ``policy`` 时 ``ALWAYS_DAILY`` 按它分层保留.
    一个库出错不挡别的库, 最后一起抛; 空间不够 (``BackupSpaceError``) 原样抛出.
    """
    now = now or datetime.now(UTC)
    root = data_dir / BACKUP_DIRNAME
    try:
        state = json.loads((root / OTHERS_STATE_FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    outcomes: dict[str, str] = {}
    errors: list[str] = []
    no_space: BackupSpaceError | None = None
    for database in sorted(data_dir.glob("*.db")):
        name = database.name
        always = name in ALWAYS_DAILY
        if name == "amane.db" or not database.is_file() or (max_bytes <= 0 and not always):
            continue
        try:
            signature = _signature(database)
            if not always and signature[0] + signature[2] > max_bytes:  # 主文件 + WAL
                outcomes[name] = "too_large"
                continue
            last = _newest(root, f"{name}.pre-migrate-{_LABEL}-*.bak", now)
            saved = state.get(name)
            if last is not None and now - last < EVERY:
                outcomes[name] = "not_due"
            elif last is not None and saved == signature:
                outcomes[name] = "unchanged"
            elif busy and last is not None and now - last < MAX_WAIT:
                outcomes[name] = "busy"
            elif backup_sqlite_database(database, dest_dir=root, label=_LABEL) is None:
                outcomes[name] = "unchanged"
            else:
                outcomes[name] = "made"
                state[name] = signature  # 备份开始前的签名, 同主库
                if keep > 0:
                    _prune(root, name, keep)
                elif always and policy is not None:
                    _prune(root, name, 0, _tiered_keepers(root, policy))
        except BackupSpaceError as exc:
            no_space = exc
        except Exception as exc:
            logger.warning("daily backup of a database failed", database=name, exc_info=True)
            errors.append(f"{name}: {exc}")
    if "made" in outcomes.values():
        try:
            write_json(root / OTHERS_STATE_FILE, state)
        except OSError:
            logger.warning("daily backup state not saved", exc_info=True)
    if errors:
        raise RuntimeError("; ".join(errors))
    if no_space is not None:
        raise no_space
    return outcomes
