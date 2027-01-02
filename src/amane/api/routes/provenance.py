"""刮削来历: 影片各步骤是按哪份设置、哪个代码版本刮出来的. 口径见 ``observability/provenance.py``."""

import asyncio
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request
from starlette.status import HTTP_202_ACCEPTED

from ...build_info import code_version
from ...db.models import SortOrder
from ...db.raw_archive import read_field_changes
from ...db.review_sort import StaleProvenanceSortField
from ...observability.provenance import ProvenanceStage, StageJudge
from ..deps import ConfigDep, RepoDep
from ..human_only import require_approval  # (fork)
from ..models.provenance import (
    FieldChangeItem,
    FieldChangesResponse,
    ProvenanceRedoRequest,
    ProvenanceRedoResponse,
    ProvenanceStageSummary,
    ProvenanceSummaryResponse,
    StaleProvenanceItem,
    StaleProvenanceResponse,
)
from ..support.provenance_redo import redo_stage, stale_fingerprints
from ..support.seen import digest, require_seen
from ..support.task_origin import task_origins

router = APIRouter(prefix="/provenance", tags=["provenance"])


@router.get("/summary")
async def provenance_summary(repo: RepoDep, config: ConfigDep) -> ProvenanceSummaryResponse:
    judge = StageJudge(config.hot)
    version = code_version()
    counts = await repo.provenance_counts(
        {stage.value: await stale_fingerprints(repo, judge, stage) for stage in judge.current}, version
    )
    return ProvenanceSummaryResponse(
        code_version=version,
        total=counts.total,
        without_record=counts.without_row,
        stages=[
            ProvenanceStageSummary(
                stage=stage,
                fingerprint=snap.fingerprint,
                recorded=counts.stages[stage.value].recorded,
                unrecorded=counts.total - counts.stages[stage.value].recorded,
                stale_settings=counts.stages[stage.value].stale_settings,
                stale_code=counts.stages[stage.value].stale_code,
            )
            for stage, snap in judge.current.items()
        ],
    )


@router.get("/stale")
async def stale_provenance(
    repo: RepoDep,
    config: ConfigDep,
    stage: ProvenanceStage,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: StaleProvenanceSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> StaleProvenanceResponse:
    """该步骤记录的设置与当前不同、且会影响结果的影片, 按影片 id 升序."""
    judge = StageJudge(config.hot)
    rows, total = await repo.list_stale_provenance(
        stage.value, await stale_fingerprints(repo, judge, stage), limit=limit, offset=offset, sort=sort, order=order
    )
    every = await repo.list_stale_provenance_ids(stage.value, await stale_fingerprints(repo, judge, stage))
    return StaleProvenanceResponse(
        stage=stage,
        fingerprint=judge.current[stage].fingerprint,
        total=total,
        seen=digest(every),  # (fork)
        items=[
            StaleProvenanceItem(
                metadata_id=row.metadata_id,
                number=row.number,
                recorded_fingerprint=row.fingerprint,
                recorded_at=datetime.fromisoformat(row.recorded_at) if row.recorded_at else None,
                task_id=row.task_id,
                code_version=row.code_version,
                changed_keys=judge.affecting_keys(stage, row.values),
            )
            for row in rows
        ],
    )


@router.post("/redo", status_code=HTTP_202_ACCEPTED)
async def redo_provenance_stage(
    request: Request, body: ProvenanceRedoRequest, repo: RepoDep, config: ConfigDep
) -> ProvenanceRedoResponse:
    """只重做一个步骤: 为选中的影片 (或该步骤设置已过期的全部影片) 派发任务; 步骤与任务的对应见 ``api/support/provenance_redo.py``."""
    if body.stage is ProvenanceStage.NFO_WRITE:  # (fork) 这一步按整理任务做, 会挪动文件
        require_approval(request, organize=True)
    if body.all_stale:
        stale = await stale_fingerprints(repo, StageJudge(config.hot), body.stage)
        ids = await repo.list_stale_provenance_ids(body.stage.value, stale)
        require_seen(body.seen, ids)  # (fork) 只重做看到的那一批
    else:
        ids = body.metadata_ids
    out = await redo_stage(repo, body.stage, ids)
    return ProvenanceRedoResponse(
        stage=body.stage,
        requested=out.requested,
        dispatched=out.dispatched,
        already_queued=out.already_queued,
        no_file=out.no_file,
        missing=out.missing,
        task_ids=out.task_ids,
    )


@router.get("/field-changes/{metadata_id}")
async def film_field_changes(
    metadata_id: int, repo: RepoDep, limit: Annotated[int, Query(ge=1, le=500)] = 200
) -> FieldChangesResponse:
    """(fork) 这部影片字段的改前改后 (程序与手改), 新的在前."""
    rows = await asyncio.to_thread(read_field_changes, "metadata", metadata_id, limit)
    items = [FieldChangeItem.model_validate(row) for row in rows]
    origins = await task_origins(repo, [item.operator for item in items])
    for item in items:
        if item.operator in origins:
            item.operator = origins[item.operator]
    return FieldChangesResponse(items=items)
