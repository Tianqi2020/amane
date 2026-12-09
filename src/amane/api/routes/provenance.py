"""刮削来历: 影片各步骤是按哪份设置、哪个代码版本刮出来的. 口径见 ``observability/provenance.py``."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from ...build_info import code_version
from ...observability.provenance import ProvenanceStage, changed_keys, snapshots
from ..deps import ConfigDep, RepoDep
from ..models.provenance import (
    ProvenanceStageSummary,
    ProvenanceSummaryResponse,
    StaleProvenanceItem,
    StaleProvenanceResponse,
)

router = APIRouter(prefix="/provenance", tags=["provenance"])


@router.get("/summary")
async def provenance_summary(repo: RepoDep, config: ConfigDep) -> ProvenanceSummaryResponse:
    current = snapshots(config.hot)
    version = code_version()
    counts = await repo.provenance_counts({stage.value: snap.fingerprint for stage, snap in current.items()}, version)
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
            for stage, snap in current.items()
        ],
    )


@router.get("/stale")
async def stale_provenance(
    repo: RepoDep,
    config: ConfigDep,
    stage: ProvenanceStage,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StaleProvenanceResponse:
    """该步骤记录的指纹与当前不同的影片, 按影片 id 升序."""
    current = snapshots(config.hot, [stage])[stage]
    rows, total = await repo.list_stale_provenance(stage.value, current.fingerprint, limit=limit, offset=offset)
    return StaleProvenanceResponse(
        stage=stage,
        fingerprint=current.fingerprint,
        total=total,
        items=[
            StaleProvenanceItem(
                metadata_id=row.metadata_id,
                number=row.number,
                recorded_fingerprint=row.fingerprint,
                recorded_at=datetime.fromisoformat(row.recorded_at) if row.recorded_at else None,
                task_id=row.task_id,
                code_version=row.code_version,
                changed_keys=changed_keys(row.values, current.values),
            )
            for row in rows
        ],
    )
