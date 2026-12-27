"""(fork) 缺项补问的进度与手动重试 (业务见 ``handlers/online_check.py``)."""

from fastapi import APIRouter

from ...enums import CompletenessItem
from ...handlers import backfill_run
from ...handlers.online_check import InventoryCache, backfill_status, retry_stopped_checks
from ...handlers.source_gaps import last_scan
from ...sources import runtime as sources_runtime
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.online_backfill import (
    BackfillRetryResponse,
    BackfillRunResponse,
    BackfillStartRequest,
    BackfillStatusResponse,
)
from ..models.source_gaps import NosourceItemCount, NosourceSummary

router = APIRouter(prefix="/online-backfill", tags=["online-backfill"])

_inventory = InventoryCache()


@router.get("")
async def get_backfill_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> BackfillStatusResponse:
    """还剩多少部、今天已问多少、各站剩多少、停下来的片和原因; 只读."""
    store = sources_runtime.get_store()
    status = await backfill_status(repo, config.hot, store=store, sessions=runtime.sessions, cache=_inventory)
    response = BackfillStatusResponse.model_validate(status, from_attributes=True)
    return response.model_copy(update={"nosource": await _nosource(repo)})


async def _nosource(repo: RepoDep) -> NosourceSummary:
    counts = await repo.source_gap_counts()
    scanned_at, waiting = last_scan(repo)
    items = [
        NosourceItemCount(
            item=item, nosource=counts.get((item, "nosource"), 0), partial=counts.get((item, "partial"), 0)
        )
        for item in CompletenessItem
        if (item, "nosource") in counts or (item, "partial") in counts
    ]
    return NosourceSummary(items=items, waiting=waiting, scanned_at=scanned_at)


@router.post("/retry")
async def retry_backfill(repo: RepoDep) -> BackfillRetryResponse:
    """把次数用完停下的片重新放回队里 (下一轮检查时排)."""
    reset = await retry_stopped_checks(repo)
    _inventory.clear()
    return BackfillRetryResponse(reset=reset)


@router.post("/start")
async def start_backfill(body: BackfillStartRequest) -> BackfillRunResponse:
    """发起一次补问 (再次调用即改份额); 会用登录账号. 定时检查 (每小时) 分批排任务, 直到停止."""
    backfill_run.start(body.daily_share)
    return BackfillRunResponse(running=True, daily_share=body.daily_share)


@router.post("/stop")
async def stop_backfill() -> BackfillRunResponse:
    """停掉发起的这一次; 设置里的自动补问不受影响."""
    backfill_run.stop()
    return BackfillRunResponse(running=False, daily_share=None)
