"""(fork) 数据库备份明细: 每份备份为什么留、有没有检查过, 以及最近的清理记录. 规则见 ``db/backup_retention``."""

import asyncio
from collections.abc import Sequence
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ...app.alerts import AlertBoard
from ...app.backup_janitor import backup_policy
from ...db import backup_sealed, backup_trash
from ...db.backup_daily import backups_dir_problem, last_daily_backup
from ...db.backup_judge import Pin, Verdict
from ...db.backup_retention import (
    BACKUP_DIRNAME,
    CheckState,
    ConfirmError,
    DropReason,
    KeepReason,
    RetentionWarning,
    SeenPin,
    WarningCode,
    confirm_pin,
    confirm_preview,
    get_cleanup_runner,
    list_backups,
    plan_retention,
    read_cleanup_log,
)
from ...failures import CODE_BACKGROUND_FAILURE
from ..deps import RuntimeDep

router = APIRouter(prefix="/data-usage/backups", tags=["data-usage"])


class BackupPinTable(BaseModel):
    table: str
    before: int
    after: int


class BackupPin(BaseModel):
    at: datetime
    """最早发现变少的那份备份的时间."""
    tables: list[BackupPinTable]
    items: list[str] = []
    """按条目比出的无故不见 (最多 20 个)."""


class BackupPinSeen(BackupPin):
    """页面上显示的那次变少: 和现状不一致时拒绝."""

    name: str
    """钉住的那份备份 (相对数据目录的路径)."""


class BackupConfirmPreview(BaseModel):
    would_delete: list[str]
    auto_enabled: bool


def _seen(body: BackupPinSeen) -> SeenPin:
    return SeenPin(body.name, body.at, {t.table: (t.before, t.after) for t in body.tables})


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
    pin: BackupPin | None = None
    """钉住不清的原因; 用户可以确认这些表的变少是正常的."""


class BackupWarning(BaseModel):
    code: WarningCode
    target: str
    table: str = ""
    before: int = 0
    after: int = 0
    at: datetime | None = None
    recorded: int = 0
    """少掉的里面有删除记录的条数."""


class BackupCleanupRecord(BaseModel):
    time: datetime
    file: str
    size_bytes: int
    reason: DropReason
    deleted: bool
    """写下记录后没删成时为假."""


class BackupTrashItem(BaseModel):
    """清掉后放在回收文件夹里的一份; 要用就把它移回 ``<数据目录>/<file>``."""

    file: str
    """原来的位置 (相对数据目录)."""
    path: str
    """现在的位置 (相对数据目录)."""
    size_bytes: int
    moved_at: datetime
    purge_at: datetime
    """到这时才真删 (超过回收文件夹上限时最旧的会提前)."""


class BackupSealedItem(BaseModel):
    """记录丢了时封存的备份: 程序从不移走、不删除, 也不算进总量上限; 只能用户逐份移走."""

    name: str
    """现在的位置 (相对数据目录)."""
    database: str
    size_bytes: int
    sealed_at: datetime
    cause: list[str]
    """封存时对不上的记录文件."""
    in_trash: bool


class BackupSealedSeen(BaseModel):
    name: str
    size_bytes: int


class BackupSealedSelection(BaseModel):
    items: list[BackupSealedSeen] = Field(min_length=1)
    """页面上选中的几份."""


class BackupSealedRemove(BackupSealedSeen):
    basis: str
    """``/sealed/contents`` 给这一份的值; 独有内容或作证的备份变了就对不上."""


class BackupSealedRemoval(BaseModel):
    items: list[BackupSealedRemove] = Field(min_length=1)
    """看过独有内容的那几份, 和看的时候是同一批."""


class BackupUniqueEntries(BaseModel):
    table: str
    count: int
    samples: list[str]


class BackupMoreRows(BaseModel):
    table: str
    rows: int
    others: int


class BackupUnique(BaseModel):
    """这一份里有、同一个库别的备份 (一起选中的不算) 没有的."""

    name: str
    checked: bool
    """影片、媒体文件、演员的条目比过了; 否则核不出来."""
    entries: list[BackupUniqueEntries]
    more_rows: list[BackupMoreRows]
    basis: str
    """移走时原样带回."""


class BackupDismiss(BaseModel):
    name: str | None = None
    """不用再找的那份; 空为「封存提示知道了」."""


class BackupDismissMissing(BaseModel):
    names: list[str] = Field(min_length=1)
    """页面上列出的找不到的封存备份."""


class BackupListResponse(BaseModel):
    entries: list[BackupEntry]
    warnings: list[BackupWarning]
    recent: list[BackupCleanupRecord]
    """最近的清理记录, 新的在前."""
    trash: list[BackupTrashItem]
    """回收文件夹里的, 最早移走的在前; 不算进总量上限."""
    sealed: list[BackupSealedItem]
    auto_enabled: bool
    cleanup_enabled: bool
    """关着时只列备份: 不清理, 下面的提醒、记录、回收文件夹、封存都是空的, 各项操作一律拒绝."""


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
    cleanup_enabled: bool
    last_run: BackupRunResult | None = None
    """最近一次清理 (自动或手动) 的结果; 手动清理进行中时为空."""
    daily_problem: str | None = None
    """(Q619) 每天备份最近一次没做成的原因; 做成后清掉. 与自动清理开不开无关."""
    daily_last_at: datetime | None = None
    """(Q619) 最近一份主库每日备份的时刻."""


def _warning(warning: RetentionWarning) -> BackupWarning:
    return BackupWarning(
        code=warning.code,
        target=warning.target,
        table=warning.table,
        before=warning.before,
        after=warning.after,
        at=warning.at,
        recorded=warning.recorded,
    )


def _pin(pin: Pin | None) -> BackupPin | None:
    if pin is None:
        return None
    return BackupPin(
        at=pin.at,
        tables=[BackupPinTable(table=t, before=b, after=a) for t, (b, a) in pin.tables.items()],
        items=list(pin.items),
    )


def _daily_problem(alerts: AlertBoard) -> str | None:
    """(Q619) 告警栏里那条每天备份的问题: 备份页和横幅说的是同一件事."""
    found = {alert.key: alert.params for alert in alerts.items()}
    if failed := found.get("daily_backup"):
        return failed.get("detail")
    if skipped := found.get(f"{CODE_BACKGROUND_FAILURE}:daily_backup_space"):
        return skipped.get("reason")
    return None


@router.get("/status")
async def database_backup_cleanup_status(runtime: RuntimeDep) -> BackupCleanupStatus:
    enabled = runtime.config.hot.backup.enabled
    runner = get_cleanup_runner()
    cleanup = runtime.config.hot.backup.auto_cleanup
    problem = _daily_problem(runtime.alerts)
    last_daily = await asyncio.to_thread(last_daily_backup, runtime.config.cold.data_dir)
    if runner is None or not cleanup:  # 关着时不带出以前的结果
        return BackupCleanupStatus(
            running=False,
            auto_enabled=enabled,
            cleanup_enabled=cleanup,
            daily_problem=problem,
            daily_last_at=last_daily,
        )
    last = runner.last_run
    return BackupCleanupStatus(
        running=runner.running,
        auto_enabled=enabled,
        cleanup_enabled=cleanup,
        daily_problem=problem,
        daily_last_at=last_daily,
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
    if not hot.backup.auto_cleanup:
        return BackupListResponse(
            entries=[
                BackupEntry(
                    database=b.database,
                    name=b.name,
                    created_at=b.when,
                    size_bytes=b.size,
                    keep=True,
                    reasons=[],
                    drop_reason=None,
                    checked=b.checked,
                    verdict=None,
                    pin=None,
                )
                for b in await asyncio.to_thread(list_backups, data_dir)
            ],
            warnings=[
                BackupWarning(code=WarningCode.DIR_UNREADABLE, target=str(broken))
                for broken in [await asyncio.to_thread(backups_dir_problem, data_dir)]
                if broken is not None
            ],
            recent=[],
            trash=[],
            sealed=[],
            auto_enabled=hot.backup.enabled,
            cleanup_enabled=False,
        )
    plan = await asyncio.to_thread(plan_retention, data_dir, backup_policy(hot.backup))
    records = await asyncio.to_thread(read_cleanup_log, data_dir)
    trash = await asyncio.to_thread(backup_trash.listing, data_dir / BACKUP_DIRNAME)
    sealed = await asyncio.to_thread(backup_sealed.list_sealed, data_dir)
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
                pin=_pin(plan.pins.get(e.name)),
            )
            for e in plan.entries
        ],
        warnings=[_warning(w) for w in plan.warnings],
        recent=[
            BackupCleanupRecord(time=r.time, file=r.file, size_bytes=r.size_bytes, reason=r.reason, deleted=r.deleted)
            for r in records
        ],
        trash=[
            BackupTrashItem(
                file=item.file,
                path=item.path.relative_to(data_dir).as_posix(),
                size_bytes=item.size,
                moved_at=item.moved_at,
                purge_at=item.purge_at,
            )
            for item in trash
        ],
        sealed=[
            BackupSealedItem(
                name=s.name,
                database=s.database,
                size_bytes=s.size,
                sealed_at=s.sealed_at,
                cause=list(s.cause),
                in_trash=s.in_trash,
            )
            for s in sealed
        ],
        auto_enabled=hot.backup.enabled,
        cleanup_enabled=True,
    )


def _require_cleanup(runtime: RuntimeDep) -> None:
    if not runtime.config.hot.backup.auto_cleanup:
        raise HTTPException(status_code=409, detail="暂不自动清理备份, 备份只增不删; 以后补好再开")


def _refused(exc: ConfirmError) -> HTTPException:
    """磁盘满单独用 507, 别的拒绝都是 409; ``detail`` 是代号, 批量做到一半的后面带 ``:已经做了几份``."""
    detail = f"{exc.code}:{exc.moved}" if exc.moved else exc.code
    return HTTPException(status_code=507 if exc.code == "disk_full" else 409, detail=detail)


def _selected(items: Sequence[BackupSealedSeen]) -> list[tuple[str, int]]:
    return [(item.name, item.size_bytes) for item in items]


@router.post("/sealed/contents", dependencies=[Depends(_require_cleanup)])
async def preview_database_backup_sealed(body: BackupSealedSelection, runtime: RuntimeDep) -> list[BackupUnique]:
    """移走前看选中的每一份里独有什么 (只算). 409: ``changed`` 页面上看到的已经过时."""
    try:
        found = await asyncio.to_thread(
            backup_sealed.unique_contents, runtime.config.cold.data_dir, _selected(body.items)
        )
    except ConfirmError as exc:
        raise _refused(exc) from exc
    return [
        BackupUnique(
            name=one.name,
            checked=one.checked,
            entries=[BackupUniqueEntries(table=e.table, count=e.count, samples=e.samples) for e in one.entries],
            more_rows=[BackupMoreRows(table=m.table, rows=m.rows, others=m.others) for m in one.more_rows],
            basis=one.basis,
        )
        for one in found
    ]


@router.post("/sealed/remove", status_code=204, dependencies=[Depends(_require_cleanup)])
async def remove_database_backup_sealed(body: BackupSealedRemoval, runtime: RuntimeDep) -> None:
    """移走选中的封存备份 (进回收文件夹, 7 天后真删). 409: ``changed`` / ``busy`` / ``write_failed``; 507: ``disk_full``."""
    try:
        basis = {item.name: item.basis for item in body.items}
        await asyncio.to_thread(backup_sealed.remove_sealed, runtime.config.cold.data_dir, _selected(body.items), basis)
    except ConfirmError as exc:
        raise _refused(exc) from exc


@router.post("/dismiss", status_code=204, dependencies=[Depends(_require_cleanup)])
async def dismiss_database_backup_notice(body: BackupDismiss, runtime: RuntimeDep) -> None:
    """「知道了」或「不用再找」. 409: ``changed`` 没有这回事, ``busy`` 正在清理; 507: ``disk_full``."""
    try:
        await asyncio.to_thread(backup_sealed.dismiss, runtime.config.cold.data_dir, body.name)
    except ConfirmError as exc:
        raise _refused(exc) from exc


@router.post("/dismiss-missing", status_code=204, dependencies=[Depends(_require_cleanup)])
async def dismiss_missing_database_backups(body: BackupDismissMissing, runtime: RuntimeDep) -> None:
    """列出的找不到的封存备份「全部不用再找」; 有一份对不上就整批不做. 错误同 ``/dismiss``."""
    try:
        await asyncio.to_thread(backup_sealed.dismiss_missing, runtime.config.cold.data_dir, body.names)
    except ConfirmError as exc:
        raise _refused(exc) from exc


@router.post("/confirm-preview", dependencies=[Depends(_require_cleanup)])
async def preview_database_backup_confirm(body: BackupPinSeen, runtime: RuntimeDep) -> BackupConfirmPreview:
    """确认之后哪几份以后会被清掉 (只算)."""
    data_dir = runtime.config.cold.data_dir
    policy = backup_policy(runtime.config.hot.backup)
    try:
        names = await asyncio.to_thread(confirm_preview, data_dir, _seen(body), policy)
    except ConfirmError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    return BackupConfirmPreview(would_delete=names, auto_enabled=runtime.config.hot.backup.enabled)


@router.post("/confirm", status_code=204, dependencies=[Depends(_require_cleanup)])
async def confirm_database_backup_change(body: BackupPinSeen, runtime: RuntimeDep) -> None:
    """确认这几张表的变少是正常的: 只记下来, 清理照原来的时间做 (自动清理关着就不删).

    409: ``changed`` 页面上看到的已经过时, ``busy`` 正在清理.
    """
    data_dir = runtime.config.cold.data_dir
    policy = backup_policy(runtime.config.hot.backup)
    try:
        with backup_sealed.writing():
            await asyncio.to_thread(confirm_pin, data_dir, _seen(body), policy)
    except ConfirmError as exc:
        raise _refused(exc) from exc
