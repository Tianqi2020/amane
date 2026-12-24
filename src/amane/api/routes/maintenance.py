"""维护接口: 清理孤儿分类实体等一次性整理."""

import asyncio
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException, Query

from ...db.models import FacetKind
from ...db.orphan_archive import find_archived, read_orphan_archive, write_orphan_archive  # (fork)
from ...db.raw_archive import ARCHIVE_DIRNAME
from ...db.repos import ORPHAN_KINDS, OrphanCleanupBusy, OrphanKindScan, OrphanRestoreConflict
from ...db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ...handlers.rescue_failures import revert_filled_elsewhere  # (fork)
from ..deps import ConfigDep, RepoDep
from ..models.maintenance import (
    ArchivedOrphan,
    OrphanCleanupRequest,
    OrphanCleanupResponse,
    OrphanItem,
    OrphanKindReport,
    RescueFilledRevertResponse,
    RestoredOrphan,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/maintenance", tags=["maintenance"])

_LIST_LIMIT = 200
_BACKUP_KEEP = 5
BUSY_DETAIL = "还有排队或运行中的任务, 等队列空了再清理"


def _report(scan: OrphanKindScan, *, deleted: bool) -> OrphanKindReport:
    return OrphanKindReport(
        kind=scan.kind,
        total=len(scan.items),
        items=[OrphanItem(id=item.id, name=item.name) for item in scan.items[:_LIST_LIMIT]],
        truncated=len(scan.items) > _LIST_LIMIT,
        unreferenced=scan.unreferenced,
        protected=scan.protected,
        deleted=len(scan.items) if deleted else 0,
    )


@router.post("/orphans")
async def cleanup_orphans(
    repo: RepoDep, config: ConfigDep, req: Annotated[OrphanCleanupRequest | None, Body()] = None
) -> OrphanCleanupResponse:
    """找出没有任何影片引用、且用户没动过的分类实体; ``dry_run=false`` 才删除.

    判定依据见 ``db/repos/orphans.py::scan_orphans``. 删除不可撤回: 删除前先用 SQLite 在线备份把数据库复制到数据目录下的
    ``backups/`` (文件名 ``amane.db.pre-migrate-orphans-<时间戳>.bak``, 保留规则见 ``db/backup_retention``), 备份失败就不删.
    队列里有任何排队或运行中的任务时 409, 等队列空了再执行 (dry_run 不受限).
    """
    req = req or OrphanCleanupRequest()
    kinds = list(req.kinds) if req.kinds is not None else list(ORPHAN_KINDS)
    if bad := [kind for kind in kinds if kind not in ORPHAN_KINDS]:
        raise HTTPException(status_code=422, detail=f"不支持的种类: {', '.join(str(k) for k in bad)}")
    if req.dry_run:
        scans = await repo.find_orphan_facets(kinds)
        return OrphanCleanupResponse(dry_run=True, kinds=[_report(scan, deleted=False) for scan in scans])

    if await repo.has_active_tasks():
        raise HTTPException(status_code=409, detail=BUSY_DETAIL)
    try:
        backup = await asyncio.to_thread(
            backup_sqlite_database,
            config.cold.db_path,
            dest_dir=config.cold.data_dir / BACKUP_DIRNAME,
            keep=_BACKUP_KEEP,
            label="orphans",
        )
    except Exception as exc:
        logger.error("orphan cleanup backup failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"数据库备份失败, 未删除任何东西: {exc}") from exc
    if backup is None:
        raise HTTPException(status_code=500, detail="数据库备份失败 (库文件不存在或为空), 未删除任何东西")
    written: list[Path | None] = []  # (fork) 留档在提交前写, 写不进就回滚
    try:
        scans = await repo.delete_orphan_facets(
            kinds, lambda scans: written.append(write_orphan_archive(config.cold.data_dir / ARCHIVE_DIRNAME, scans))
        )
    except OrphanCleanupBusy as exc:
        raise HTTPException(status_code=409, detail=BUSY_DETAIL) from exc
    except OSError as exc:
        logger.error("orphan cleanup archive failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"留档写不进, 未删除任何东西: {exc}") from exc
    deleted: dict[FacetKind, int] = {scan.kind: len(scan.items) for scan in scans}
    archive = written[0] if written else None
    logger.info(
        "orphan facets deleted",
        backup=str(backup),
        archive=str(archive) if archive else None,
        **{str(kind): count for kind, count in deleted.items()},
    )
    return OrphanCleanupResponse(
        dry_run=False,
        kinds=[_report(scan, deleted=True) for scan in scans],
        deleted_total=sum(deleted.values()),
        backup=str(backup),
        archive=str(archive) if archive else None,
    )


@router.get("/orphans/archive")
async def list_orphan_archive(
    config: ConfigDep, limit: Annotated[int, Query(ge=1, le=500)] = 100
) -> list[ArchivedOrphan]:
    """(fork) 最近清掉的空条目 (新的在前), 可按条放回."""
    found = await asyncio.to_thread(read_orphan_archive, config.cold.data_dir / ARCHIVE_DIRNAME, limit)
    return [
        ArchivedOrphan(file=file, kind=FacetKind(kind), id=row["id"], name=row["raw"]["name"])
        for file, kind, row in found
    ]


@router.post("/orphans/restore")
async def restore_orphan(req: ArchivedOrphan, repo: RepoDep, config: ConfigDep) -> RestoredOrphan:
    """(fork) 按留档放回一个条目与连带记录; 放回过的不再当空条目清."""
    row = await asyncio.to_thread(
        find_archived, config.cold.data_dir / ARCHIVE_DIRNAME, req.file, str(req.kind), req.id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="留档里没有这一条")
    try:
        _, missing = await repo.restore_orphan(req.kind, row)
    except OrphanRestoreConflict as exc:
        raise HTTPException(status_code=409, detail="同名条目已经在库里") from exc
    logger.info("orphan entry restored", kind=str(req.kind), name=row["raw"]["name"], missing=missing)
    return RestoredOrphan(missing=missing)


@router.post("/rescue-filled/revert")
async def revert_rescue_filled(repo: RepoDep) -> RescueFilledRevertResponse:  # (fork)
    """撤销「兜底失败行自动结案」: ``resolved_by=filled_elsewhere`` 的行恢复成未解决 (``scraping.rescue_resolve_filled`` 仍开着时
    下次启动或下次刮削写库后会再结案, 要长期保留先关掉这个设置)."""
    return RescueFilledRevertResponse(reopened=await revert_filled_elsewhere(repo))
