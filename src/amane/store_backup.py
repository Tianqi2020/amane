"""(fork) 主库以外的独立库 (``sources.db`` 等) 改结构之前的备份.

它们不走 Alembic, 各自在第一次打开时升 ``user_version`` 或补列, 没有降级代码. 改之前按 ``amane.db`` 迁移前备份的写法
(在线备份, 含 WAL, ``<库名>.pre-migrate-<旧版本>-<UTC>.bak``) 写进 ``backups/``; 备份做不成就不改, 抛 ``StoreUpgradeError``.
只建表 / 建索引不算改结构. 退回办法见 ``docs/dev/database.md``.

都是同步函数, 异步的调用方放进 ``asyncio.to_thread``.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Collection, Mapping
from pathlib import Path

import structlog

from . import failures, task_issues

logger = structlog.get_logger()

RETRY_SECONDS = 600.0
"""备份失败后这么久之内不重做: 大库抄到一半失败时, 不能每写一条记录就再抄一遍."""

_failed: dict[Path, tuple[float, str]] = {}
_lock = threading.Lock()
"""同一时刻只做一份: 两个连接同时打开同一个旧库时, 第二个等第一个做完."""


class StoreUpgradeError(RuntimeError):
    """升级前备份没做成, 库没有改动."""


def _has_bytes(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _read(path: Path) -> tuple[int, dict[str, set[str]]]:
    """``(user_version, {表: 列名})``."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = [str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        columns = {t: {str(r[0]) for r in conn.execute("SELECT name FROM pragma_table_info(?)", (t,))} for t in tables}
    return version, columns


def _backup(path: Path, label: str) -> Path | None:
    key = path.resolve()
    until, reason = _failed.get(key, (0.0, ""))
    if time.monotonic() < until:
        task_issues.fail(reason)  # 这期间写进这个库的内容会丢: 正在跑的任务不能算做成了
        raise StoreUpgradeError(reason)
    # 放函数里: 各独立库模块引本模块, 模块级引 ``amane.db`` 会成环
    from .db import upgrade_marker
    from .db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database

    # (fork, Q615) 上次备份完升级没做成、库没变过: 不再抄一份
    if (previous := upgrade_marker.reusable_backup(path, label)) is not None:
        return previous
    try:
        made = backup_sqlite_database(path, dest_dir=path.parent / BACKUP_DIRNAME, label=label)
    except Exception as exc:
        reason = f"{path.name} 升级前备份没做成, 没有升级, 库没有改动: {exc}"
        _failed[key] = (time.monotonic() + RETRY_SECONDS, reason)
        logger.error("store upgrade blocked: backup failed", database=path.name, version=label, error=str(exc))
        failures.note(
            f"store_upgrade:{path.name}",
            f"{path.name} 没有升级, 暂时用不了",
            reason,
            threshold=1,
            hint="检查数据盘的剩余空间; 10 分钟后自动重试, 升级前这个库写不进",
        )
        task_issues.fail(reason)
        raise StoreUpgradeError(reason) from exc
    _failed.pop(key, None)
    failures.ok(f"store_upgrade:{path.name}")
    if made is not None:
        upgrade_marker.write(path, label, made)
    logger.info("store backed up before upgrade", database=path.name, version=label, backup=str(made))
    return made


def backup_if_outdated(path: Path | str, current: int) -> Path | None:
    """库里有表且 ``user_version`` 比 ``current`` 旧时先备份. 没有这个库、空库返回 None."""
    path = Path(path)
    with _lock:
        if not _has_bytes(path):
            return None
        version, tables = _read(path)
        if not tables or version >= current:
            return None
        return _backup(path, f"v{version}")


def backup_if_columns_missing(path: Path | str, wanted: Mapping[str, Collection[str]]) -> Path | None:
    """``wanted`` 里有表已经在、却缺列 (打开时会补列) 时先备份. 还没有的表不算."""
    path = Path(path)
    with _lock:
        if not _has_bytes(path):
            return None
        version, tables = _read(path)
        if not any(table in tables and set(columns) - tables[table] for table, columns in wanted.items()):
            return None
        return _backup(path, f"v{version}-columns")
