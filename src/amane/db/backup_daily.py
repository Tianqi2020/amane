"""(fork) 每天一次的主库备份: 主库没变化就不做; 有任务在跑时顺延, 但主库最多 3 天没有新备份.

失败抛给调用方告警, 下一轮再试.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog

from .backup_files import write_json
from .backup_retention import backup_stamp
from .sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database

STATE_FILE = "daily.json"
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
