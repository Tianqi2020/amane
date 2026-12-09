"""维护接口: 清理孤儿分类实体等一次性整理."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException

from ...app.resume import RESUME_TYPES
from ...db.models import FacetKind, TaskStatus
from ...db.repos import ORPHAN_KINDS
from ..deps import RepoDep
from ..models.maintenance import OrphanCleanupRequest, OrphanCleanupResponse, OrphanItem, OrphanKindReport

logger = structlog.get_logger()

router = APIRouter(prefix="/maintenance", tags=["maintenance"])

_LIST_LIMIT = 200


@router.post("/orphans")
async def cleanup_orphans(
    repo: RepoDep, req: Annotated[OrphanCleanupRequest | None, Body()] = None
) -> OrphanCleanupResponse:
    """找出没有任何影片引用、且用户没动过的分类实体; ``dry_run=false`` 才删除.

    判定依据见 ``db/repos/orphans.py::scan_orphans``. 删除时队列里有排队或运行中的刮削 / 整理 / 刷新 / 演员刮削则 409, 等队列空了再执行.
    """
    req = req or OrphanCleanupRequest()
    kinds = list(req.kinds) if req.kinds is not None else list(ORPHAN_KINDS)
    if bad := [kind for kind in kinds if kind not in ORPHAN_KINDS]:
        raise HTTPException(status_code=422, detail=f"不支持的种类: {', '.join(str(k) for k in bad)}")
    if not req.dry_run:
        busy = await repo.find_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=RESUME_TYPES)
        if busy:
            raise HTTPException(status_code=409, detail=f"还有 {len(busy)} 个排队或运行中的任务, 等队列空了再清理")
    scans = await repo.find_orphan_facets(kinds)
    deleted: dict[FacetKind, int] = {}
    if not req.dry_run:
        deleted = await repo.delete_orphan_facets(kinds)
        logger.info("orphan facets deleted", **{str(kind): count for kind, count in deleted.items()})
    reports = [
        OrphanKindReport(
            kind=scan.kind,
            total=len(scan.items),
            items=[OrphanItem(id=item.id, name=item.name) for item in scan.items[:_LIST_LIMIT]],
            truncated=len(scan.items) > _LIST_LIMIT,
            unreferenced=scan.unreferenced,
            protected=scan.protected,
            deleted=deleted.get(scan.kind, 0),
        )
        for scan in scans
    ]
    return OrphanCleanupResponse(dry_run=req.dry_run, kinds=reports, deleted_total=sum(deleted.values()))
