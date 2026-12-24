"""维护接口: 清理孤儿分类实体等一次性整理."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException

from ... import failures  # (fork)
from ...db.models import FacetKind
from ...db.raw_archive import ARCHIVE_DIRNAME
from ...db.repos import ORPHAN_KINDS, OrphanCleanupBusy, OrphanKindScan
from ...db.sqlite_migrate import BACKUP_DIRNAME, backup_sqlite_database
from ...handlers.rescue_failures import revert_filled_elsewhere  # (fork)
from ..deps import ConfigDep, RepoDep
from ..models.maintenance import (
    OrphanCleanupRequest,
    OrphanCleanupResponse,
    OrphanItem,
    OrphanKindReport,
    RescueFilledRevertResponse,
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


def _write_archive(directory: Path, scans: list[OrphanKindScan]) -> Path | None:
    """被删实体的整行留档: ``archive/orphan-cleanup-<时间戳>.jsonl``, 每行 ``{"kind", "row"}``; 没有可写的行返回 None.
    留档失败只记 error (数据库备份已在删除前生成, 仍可追溯)."""
    rows = [(scan.kind, row) for scan in scans for row in scan.archived]
    if not rows:
        return None
    path = directory / f"orphan-cleanup-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    try:
        with failures.watch("orphan_archive", "孤儿清理的留档写不进", threshold=1, hint="删除前另有整库备份"):
            directory.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as fh:
                for kind, row in rows:
                    fh.write(json.dumps({"kind": str(kind), "row": row}, ensure_ascii=False) + "\n")
    except OSError:
        logger.error("orphan cleanup archive failed", path=str(path), exc_info=True)
        return None
    return path


@router.post("/orphans")
async def cleanup_orphans(
    repo: RepoDep, config: ConfigDep, req: Annotated[OrphanCleanupRequest | None, Body()] = None
) -> OrphanCleanupResponse:
    """找出没有任何影片引用、且用户没动过的分类实体; ``dry_run=false`` 才删除.

    判定依据见 ``db/repos/orphans.py::scan_orphans``. 删除不可撤回: 删除前先用 SQLite 在线备份把数据库复制到数据目录下的
    ``backups/`` (文件名 ``amane.db.pre-migrate-orphans-<时间戳>.bak``, 保留最近 5 份), 备份失败就不删.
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
    try:
        scans = await repo.delete_orphan_facets(kinds)
    except OrphanCleanupBusy as exc:
        raise HTTPException(status_code=409, detail=BUSY_DETAIL) from exc
    deleted: dict[FacetKind, int] = {scan.kind: len(scan.items) for scan in scans}
    archive = await asyncio.to_thread(_write_archive, config.cold.data_dir / ARCHIVE_DIRNAME, scans)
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


@router.post("/rescue-filled/revert")
async def revert_rescue_filled(repo: RepoDep) -> RescueFilledRevertResponse:  # (fork)
    """撤销「兜底失败行自动结案」: ``resolved_by=filled_elsewhere`` 的行恢复成未解决 (``scraping.rescue_resolve_filled`` 仍开着时
    下次启动或下次刮削写库后会再结案, 要长期保留先关掉这个设置)."""
    return RescueFilledRevertResponse(reopened=await revert_filled_elsewhere(repo))
