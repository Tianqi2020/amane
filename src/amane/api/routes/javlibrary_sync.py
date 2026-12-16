"""JavLibrary 状态同步 (fork): 状态、手动触发、「删掉的片」设置、想要清单."""

import asyncio
import math
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...crawlers.registry import registry
from ...db import TaskStatus
from ...db.models import TaskType
from ...db.repos import LedgerEntry
from ...handlers import JavlibrarySyncPayload, JavlibrarySyncResult
from ...javlibrary_sync import gateway as sync_gateway
from ...javlibrary_sync.codes import fold_key
from ...javlibrary_sync.evidence import deleted_numbers
from ...javlibrary_sync.executor import DELETE_SPIKE_MIN, DELETE_SPIKE_RATIO
from ...javlibrary_sync.plan import FilmStatus, LedgerMarks, Plan, plan_actions
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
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


async def _plan(repo: RepoDep, include_deleted: bool | None) -> tuple[Plan, dict[str, LedgerEntry]]:
    """按「账本里我们最后写入的状态」代替账号现状估算动作 (不联网); 删掉的片的归档只在确有候选时才读."""
    view = await repo.javlibrary_library_view()
    ledger = await repo.javlibrary_ledger()
    in_library = {fold_key(key) for key in view.films}
    candidates = [key for key in ledger if fold_key(key) not in in_library]
    evidence = await asyncio.to_thread(deleted_numbers) if candidates else set()
    plan = plan_actions(
        view.films,
        {key: LedgerMarks(row.owned, row.watched) for key, row in ledger.items()},
        [key for key, row in ledger.items() if row.owned],
        [key for key, row in ledger.items() if row.watched],
        include_deleted,
        evidence,
    )
    return plan, ledger


def _spiking(plan: Plan, ledger: dict[str, LedgerEntry]) -> set[str]:
    deleting = {a.number for a in plan.actions if a.status is FilmStatus.DELETED}
    limit = max(DELETE_SPIKE_MIN, math.ceil(len(ledger) * DELETE_SPIKE_RATIO))
    if len(deleting) <= limit or all(ledger[key].delete_confirmed for key in deleting if key in ledger):
        return set()
    return deleting


async def _status(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncStatus:
    cfg = config.hot.javlibrary_sync
    plan, ledger = await _plan(repo, cfg.include_deleted)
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
    return JavlibrarySyncStatus(
        enabled=cfg.enabled,
        include_deleted=cfg.include_deleted,
        cron=cfg.cron,
        running=bool(active),
        write_locked=not sync_gateway.FAVORITE_TYPE_VERIFIED,
        test_mode=config.hot.test_mode.enabled,
        delete_spike=len(_spiking(plan, ledger)),
        ledger_total=len(ledger),
        pending_add=sum(1 for a in plan.actions if a.add),
        pending_remove=sum(1 for a in plan.actions if not a.add),
        deleted_total=plan.deleted_total,
        deleted_pending=plan.deleted_pending,
        wanted_count=await repo.javlibrary_wanted_count(),
        last_run=last_run,
    )


@router.get("/status")
async def javlibrary_sync_status(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncStatus:
    return await _status(repo, config)


@router.post("/run", status_code=202)
async def run_javlibrary_sync(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncRunResponse:
    """立即同步. 总开关关着 409; 已有同步任务在排队或运行时 409."""
    if not config.hot.javlibrary_sync.enabled:
        raise HTTPException(status_code=409, detail="JavLibrary 同步未启用")
    task = await repo.create_task_if_none_active(
        TaskType.JAVLIBRARY_SYNC,
        JavlibrarySyncPayload(),
        priority=interactive_priority(config.hot, TaskType.JAVLIBRARY_SYNC),  # (fork) 交互任务提档
    )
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
    return await _status(repo, config)


@router.post("/confirm-deletes")
async def confirm_deletes(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncStatus:
    """确认删除刹车拦下的这一批「删掉的片」: 标记它们, 下次同步才会撤它们账号上的标记. 只有选了「包括」时才有这一批."""
    if config.hot.javlibrary_sync.include_deleted is not True:
        raise HTTPException(status_code=409, detail="「删掉的片」没有选「包括」, 没有要确认的批次")
    plan, ledger = await _plan(repo, True)
    batch = _spiking(plan, ledger)
    changed = await repo.javlibrary_ledger_confirm_deletes(batch)
    logger.info("javlibrary sync deletes confirmed", batch=len(batch), changed=changed)
    return await _status(repo, config)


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
