"""(fork) 数据库备份明细: 每份备份为什么留、有没有检查过, 以及最近的清理记录. 规则见 ``db/backup_retention``."""

import asyncio
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from ...app.backup_janitor import backup_policy
from ...db.backup_retention import (
    CheckState,
    DropReason,
    KeepReason,
    WarningCode,
    get_cleanup_runner,
    plan_retention,
    read_cleanup_log,
)
from ..deps import RuntimeDep

router = APIRouter(prefix="/data-usage/backups", tags=["data-usage"])


class BackupEntry(BaseModel):
    database: str
    name: str
    """相对数据目录的路径."""
    created_at: datetime
    size_bytes: int
    keep: bool
    reasons: list[KeepReason]
    drop_reason: DropReason | None = None
    checked: CheckState | None = None
    """``None`` 表示还没检查过 (下次清理时检查)."""
    missing_tables: list[str]
    """正在用的库里有数据、备份里还没有的表."""
    short_tables: list[str]
    """备份里是空的或行数不到一半的表."""


class BackupWarning(BaseModel):
    code: WarningCode
    target: str


class BackupCleanupRecord(BaseModel):
    time: datetime
    file: str
    size_bytes: int
    reason: DropReason


class BackupListResponse(BaseModel):
    entries: list[BackupEntry]
    warnings: list[BackupWarning]
    recent: list[BackupCleanupRecord]
    """最近的清理记录, 新的在前."""
    auto_enabled: bool


class BackupRunResult(BaseModel):
    finished_at: datetime
    deleted: int
    freed_bytes: int
    warnings: list[BackupWarning]
    skipped: str | None = None
    """整轮没做完的原因: ``not_writable`` / ``stopped`` / ``failed``."""


class BackupCleanupStatus(BaseModel):
    running: bool
    """正在核对 / 清理 (自动的或手动的)."""
    last_manual: BackupRunResult | None = None
    """本次启动以来最近一次手动清理的结果; 进行中时为空."""


@router.get("/status")
async def database_backup_cleanup_status() -> BackupCleanupStatus:
    runner = get_cleanup_runner()
    if runner is None:
        return BackupCleanupStatus(running=False)
    last = runner.last_manual
    return BackupCleanupStatus(
        running=runner.running,
        last_manual=None
        if last is None
        else BackupRunResult(
            finished_at=last.finished_at,
            deleted=len(last.result.deleted),
            freed_bytes=last.result.freed_bytes,
            warnings=[BackupWarning(code=w.code, target=w.target) for w in last.result.warnings],
            skipped=last.result.skipped,
        ),
    )


@router.get("")
async def list_database_backups(runtime: RuntimeDep) -> BackupListResponse:
    """只算不删: 按当前设置列出每份备份的去留."""
    hot = runtime.config.hot
    data_dir = runtime.config.cold.data_dir
    plan = await asyncio.to_thread(plan_retention, data_dir, backup_policy(hot.backup))
    records = await asyncio.to_thread(read_cleanup_log, data_dir)
    return BackupListResponse(
        entries=[
            BackupEntry(
                database=e.item.db,
                name=e.name,
                created_at=e.item.when,
                size_bytes=e.item.size,
                keep=e.keep,
                reasons=e.reasons,
                drop_reason=e.drop_reason,
                checked=e.checked,
                missing_tables=e.missing_tables,
                short_tables=e.short_tables,
            )
            for e in plan.entries
        ],
        warnings=[BackupWarning(code=w.code, target=w.target) for w in plan.warnings],
        recent=[
            BackupCleanupRecord(time=r.time, file=r.file, size_bytes=r.size_bytes, reason=r.reason) for r in records
        ],
        auto_enabled=hot.backup.enabled,
    )
