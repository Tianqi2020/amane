"""(fork) 每天一次的主库备份: 主库没变化就不做, 有任务在跑时顺延; 失败抛给调用方告警, 下一轮再试."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database

STATE_FILE = "daily.json"
EVERY = timedelta(hours=24)


def _signature(database: Path) -> list[int]:
    found: list[int] = []
    for path in (database, database.with_name(database.name + "-wal")):
        try:
            stat = path.stat()
            found += [stat.st_size, stat.st_mtime_ns]
        except FileNotFoundError:
            found += [0, 0]
    return found


def daily_backup(data_dir: Path, *, busy: bool, now: datetime | None = None) -> str:
    """返回 ``made`` / ``not_due`` / ``unchanged`` / ``busy``."""
    now = now or datetime.now(UTC)
    database = data_dir / "amane.db"
    state = data_dir / BACKUP_DIRNAME / STATE_FILE
    try:
        saved = json.loads(state.read_text(encoding="utf-8"))
        last, signature = datetime.fromisoformat(saved["time"]), saved["signature"]
    except OSError, ValueError, KeyError, TypeError:
        last, signature = None, None
    if last is not None and timedelta(0) <= now - last < EVERY:
        return "not_due"
    if signature == _signature(database):
        return "unchanged"
    if busy:
        return "busy"
    if backup_sqlite_database(database, dest_dir=data_dir / BACKUP_DIRNAME, label="daily") is None:
        return "unchanged"
    state.write_text(json.dumps({"time": now.isoformat(), "signature": _signature(database)}), encoding="utf-8")
    return "made"
