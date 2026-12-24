"""(fork) 数据库备份明细: 每份备份为什么留、有没有检查过, 以及最近的清理记录. 规则见 ``db/backup_retention``."""

import asyncio
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...app.backup_janitor import backup_policy
from ...db.backup_judge import Verdict
from ...db.backup_retention import (
    CheckState,
    DropReason,
    KeepReason,
    RetentionWarning,
    WarningCode,
    confirm_pin,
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
    verdict: Verdict | None = None
    """完整 / 内容变少 / 缺表."""
    pinned: bool = False
    """内容变少之前的最后一份好备份, 不清; 用户可以确认那次变少是正常的."""


class BackupWarning(BaseModel):
    code: WarningCode
    target: str
    table: str = ""
    before: int = 0
    after: int = 0
    at: datetime | None = None


class BackupCleanupRecord(BaseModel):
    time: datetime
    file: str
    size_bytes: int
    reason: DropReason
    deleted: bool
    """写下记录后没删成时为假."""


class BackupListResponse(BaseModel):
    entries: list[BackupEntry]
    warnings: list[BackupWarning]
    recent: list[BackupCleanupRecord]
    """最近的清理记录, 新的在前."""
    auto_enabled: bool


class BackupRunResult(BaseModel):
    finished_at: datetime
    manual: bool
    deleted: int
    freed_bytes: int
    warnings: list[BackupWarning]
    skipped: str | None = None
    """整轮没做完的原因: ``not_writable`` / ``backups_is_link`` / ``failed``."""
    detail: str = ""


class BackupCleanupStatus(BaseModel):
    running: bool
    """正在核对 / 清理 (自动的或手动的)."""
    auto_enabled: bool
    last_run: BackupRunResult | None = None
    """最近一次清理 (自动或手动) 的结果; 手动清理进行中时为空."""


def _warning(warning: RetentionWarning) -> BackupWarning:
    return BackupWarning(
        code=warning.code,
        target=warning.target,
        table=warning.table,
        before=warning.before,
        after=warning.after,
        at=warning.at,
    )


@router.get("/status")
async def database_backup_cleanup_status(runtime: RuntimeDep) -> BackupCleanupStatus:
    enabled = runtime.config.hot.backup.enabled
    runner = get_cleanup_runner()
    if runner is None:
        return BackupCleanupStatus(running=False, auto_enabled=enabled)
    last = runner.last_run
    return BackupCleanupStatus(
        running=runner.running,
        auto_enabled=enabled,
        last_run=None
        if last is None
        else BackupRunResult(
            finished_at=last.finished_at,
            manual=last.manual,
            deleted=last.deleted,
            freed_bytes=last.freed_bytes,
            warnings=[_warning(w) for w in last.warnings],
            skipped=last.skipped,
            detail=last.detail,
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
                verdict=e.verdict,
                pinned=e.pinned,
            )
            for e in plan.entries
        ],
        warnings=[_warning(w) for w in plan.warnings],
        recent=[
            BackupCleanupRecord(time=r.time, file=r.file, size_bytes=r.size_bytes, reason=r.reason, deleted=r.deleted)
            for r in records
        ],
        auto_enabled=hot.backup.enabled,
    )


class BackupConfirmRequest(BaseModel):
    name: str
    """钉住的那份备份 (相对数据目录的路径)."""


@router.post("/confirm", status_code=204)
async def confirm_database_backup_change(body: BackupConfirmRequest, runtime: RuntimeDep) -> None:
    """确认这份备份之后行数变少是正常变化: 解除钉住, 之后从变少后的那份起比."""
    data_dir = runtime.config.cold.data_dir
    policy = backup_policy(runtime.config.hot.backup)
    if not await asyncio.to_thread(confirm_pin, data_dir, body.name, policy):
        raise HTTPException(status_code=404, detail="backup is not pinned")
    runner = get_cleanup_runner()
    if runner is not None:
        runner.request(manual=True)
