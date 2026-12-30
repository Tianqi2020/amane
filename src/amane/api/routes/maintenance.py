"""维护接口: 清理孤儿分类实体等一次性整理."""

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException

from ...db.models import FacetKind
from ...db.repos import ORPHAN_KINDS, OrphanCleanupBusy, OrphanKindScan
from ...db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ...handlers.actor_retry import retrying_sites  # (fork)
from ...handlers.rescue_failures import FILLED_ELSEWHERE, revert_filled_elsewhere  # (fork)
from ..deps import ConfigDep, RepoDep
from ..models.maintenance import (
    OrphanCleanupRequest,
    OrphanCleanupResponse,
    OrphanItem,
    OrphanKindReport,
    RescueFilledListResponse,
    RescueFilledRevertRequest,
    RescueFilledRevertResponse,
)
from ..support.seen import digest, require_seen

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


def _orphan_keys(scans: list[OrphanKindScan]) -> list[str]:
    return [f"{scan.kind.value}:{item.id}" for scan in scans for item in scan.items]


@router.post("/orphans")
async def cleanup_orphans(
    repo: RepoDep, config: ConfigDep, req: Annotated[OrphanCleanupRequest | None, Body()] = None
) -> OrphanCleanupResponse:
    """找出没有任何影片引用、且用户没动过的分类实体; ``dry_run=false`` 才删除.

    判定依据见 ``db/repos/orphans.py::scan_orphans``. 删掉的条目可在修改记录里放回; 另外删除前先用 SQLite 在线备份把数据库复制到数据目录下的
    ``backups/`` (文件名 ``amane.db.pre-migrate-orphans-<时间戳>.bak``, 保留规则见 ``db/backup_retention``), 备份失败就不删.
    队列里有任何排队或运行中的任务时 409, 等队列空了再执行 (dry_run 不受限).
    """
    req = req or OrphanCleanupRequest()
    kinds = list(req.kinds) if req.kinds is not None else list(ORPHAN_KINDS)
    if bad := [kind for kind in kinds if kind not in ORPHAN_KINDS]:
        raise HTTPException(status_code=422, detail=f"不支持的种类: {', '.join(str(k) for k in bad)}")
    sites = retrying_sites(config.hot)  # (fork)
    if req.dry_run:
        scans = await repo.find_orphan_facets(kinds, retry_sites=sites)
        return OrphanCleanupResponse(
            dry_run=True,
            kinds=[_report(scan, deleted=False) for scan in scans],
            seen=digest(_orphan_keys(scans)),
        )

    # (fork) 只删预演时看到的那一批
    require_seen(req.seen, _orphan_keys(await repo.find_orphan_facets(kinds, retry_sites=sites)))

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
    try:
        scans = await repo.delete_orphan_facets(  # (fork) 删之前记进修改记录, 写不进就回滚
            kinds, retry_sites=sites, expect=lambda found: require_seen(req.seen, _orphan_keys(found))
        )
    except OrphanCleanupBusy as exc:
        raise HTTPException(status_code=409, detail=BUSY_DETAIL) from exc
    except OSError as exc:
        logger.error("orphan cleanup archive failed", exc_info=True)
        raise HTTPException(status_code=500, detail=f"留档写不进, 未删除任何东西: {exc}") from exc
    deleted: dict[FacetKind, int] = {scan.kind: len(scan.items) for scan in scans}
    logger.info(
        "orphan facets deleted",
        backup=str(backup),
        **{str(kind): count for kind, count in deleted.items()},
    )
    return OrphanCleanupResponse(
        dry_run=False,
        kinds=[_report(scan, deleted=True) for scan in scans],
        deleted_total=sum(deleted.values()),
        backup=str(backup),
    )


@router.get("/rescue-filled")
async def list_rescue_filled(repo: RepoDep) -> RescueFilledListResponse:  # (fork)
    ids = await repo.rescue_failure_ids_resolved_by(FILLED_ELSEWHERE)
    return RescueFilledListResponse(count=len(ids), seen=digest(ids))


@router.post("/rescue-filled/revert")
async def revert_rescue_filled(req: RescueFilledRevertRequest, repo: RepoDep) -> RescueFilledRevertResponse:  # (fork)
    """撤销「兜底失败行自动结案」: ``resolved_by=filled_elsewhere`` 的行恢复成未解决 (``scraping.rescue_resolve_filled`` 仍开着时
    下次启动或下次刮削写库后会再结案, 要长期保留先关掉这个设置)."""
    ids = await repo.rescue_failure_ids_resolved_by(FILLED_ELSEWHERE)
    require_seen(req.seen, ids)
    return RescueFilledRevertResponse(reopened=await revert_filled_elsewhere(repo, ids))
