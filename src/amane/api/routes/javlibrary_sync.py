"""JavLibrary 状态同步 (fork): 状态、手动触发、「删掉的片」设置、想要清单."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...crawlers.registry import registry
from ...db import TaskStatus
from ...db.models import TaskType
from ...handlers import JavlibrarySyncPayload, JavlibrarySyncResult
from ...javlibrary_sync.plan import plan_actions
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.javlibrary_sync import (
    IncludeDeletedRequest,
    JavlibrarySyncLastRun,
    JavlibrarySyncRunResponse,
    JavlibrarySyncStatus,
    WantedItem,
    WantedListResponse,
)
from .config import save_config_patch

logger = structlog.get_logger()

router = APIRouter(prefix="/javlibrary-sync", tags=["javlibrary-sync"])

SITE = "javlibrary"
_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)


def _base_url(config: ConfigDep) -> str:
    site = config.hot.scraping.site_config.get(SITE)
    if site is not None and site.base_url:
        return site.base_url.rstrip("/")
    cls = registry.get(SITE)
    return cls.profile().base_url.rstrip("/") if cls is not None else "https://www.javlibrary.com"


@router.get("/status")
async def javlibrary_sync_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> JavlibrarySyncStatus:
    cfg = config.hot.javlibrary_sync
    view = await repo.javlibrary_library_view()
    ledger = await repo.javlibrary_ledger()
    # 账号现状没法不联网知道: 用「我们最后写入的状态」当替身估算还差多少 (真正的动作在同步时按读到的清单算).
    marked = [key for key, row in ledger.items() if row.owned or row.watched]
    plan = plan_actions(
        view.films,
        marked,
        {key for key, row in ledger.items() if row.owned},
        {key for key, row in ledger.items() if row.watched},
        cfg.include_deleted,
    )
    active = await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.JAVLIBRARY_SYNC])
    latest = await repo.list_tasks(task_types=[TaskType.JAVLIBRARY_SYNC], limit=1)
    last_run: JavlibrarySyncLastRun | None = None
    task = latest[0] if latest else None
    if task is not None and task.id is not None:
        result = JavlibrarySyncResult.model_validate(task.result) if task.result else None
        last_run = JavlibrarySyncLastRun(
            task_id=task.id,
            status=task.status,
            finished_at=task.finished_at,
            error=task.error,
            result=result,
        )
    session = runtime.sessions.get(SITE) if runtime.sessions is not None else None
    return JavlibrarySyncStatus(
        enabled=cfg.enabled,
        include_deleted=cfg.include_deleted,
        cron=cfg.cron,
        running=bool(active),
        login_circuit_open=session is not None and session.circuit_open(),
        ledger_total=len(ledger),
        pending_add=sum(1 for a in plan.actions if a.add),
        pending_remove=sum(1 for a in plan.actions if not a.add),
        deleted_total=plan.deleted_total,
        deleted_pending=plan.deleted_pending,
        wanted_count=await repo.javlibrary_wanted_count(),
        last_run=last_run,
    )


@router.post("/run", status_code=202)
async def run_javlibrary_sync(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncRunResponse:
    """立即同步. 总开关关着 409; 已有同步任务在排队或运行时 409."""
    if not config.hot.javlibrary_sync.enabled:
        raise HTTPException(status_code=409, detail="JavLibrary 同步未启用")
    task = await repo.create_task_if_none_active(TaskType.JAVLIBRARY_SYNC, JavlibrarySyncPayload())
    if task is None or task.id is None:
        raise HTTPException(status_code=409, detail="已有同步任务在排队或运行")
    logger.info("javlibrary sync submitted", task_id=task.id)
    return JavlibrarySyncRunResponse(task_id=task.id)


@router.put("/include-deleted")
async def set_include_deleted(
    req: IncludeDeletedRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> JavlibrarySyncStatus:
    """决定片库里删掉的片要不要一并从账号撤掉标记 (只能在 包括 / 不包括 之间选; 「未决定」是出厂状态)."""
    await save_config_patch({"javlibrary_sync": {"include_deleted": req.value}}, config, runtime, repo)
    logger.info("javlibrary sync include_deleted set", value=req.value)
    return await javlibrary_sync_status(repo, config, runtime)


@router.get("/wanted")
async def javlibrary_wanted(
    repo: RepoDep,
    config: ConfigDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WantedListResponse:
    """账号上点了「我想要」的片 (番号、站内编号、首次看到的时间)."""
    rows, total = await repo.javlibrary_wanted_list(limit=limit, offset=offset)
    base = _base_url(config)
    return WantedListResponse(
        items=[
            WantedItem(
                number=row.number,
                video_code=row.video_code,
                url=f"{base}/cn/?v={row.video_code}",
                first_seen_at=row.first_seen_at,
            )
            for row in rows
        ],
        total=total,
    )
