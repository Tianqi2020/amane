"""(fork) 缺项补问的进度与手动重试 (业务见 ``handlers/online_check.py``)."""

from fastapi import APIRouter

from ...handlers.online_check import backfill_status, retry_stopped_checks
from ...sources import runtime as sources_runtime
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.online_backfill import BackfillRetryResponse, BackfillStatusResponse

router = APIRouter(prefix="/online-backfill", tags=["online-backfill"])


@router.get("")
async def get_backfill_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> BackfillStatusResponse:
    """还剩多少部、今天已问多少、各站剩多少、停下来的片和原因; 只读."""
    status = await backfill_status(repo, config.hot, store=sources_runtime.get_store(), sessions=runtime.sessions)
    return BackfillStatusResponse.model_validate(status, from_attributes=True)


@router.post("/retry")
async def retry_backfill(repo: RepoDep) -> BackfillRetryResponse:
    """把次数用完停下的片重新放回队里 (下一轮检查时排)."""
    return BackfillRetryResponse(reset=await retry_stopped_checks(repo))
