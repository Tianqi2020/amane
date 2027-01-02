from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import structlog
from croniter import croniter
from fastapi import APIRouter, HTTPException, Request, Response  # (fork)
from pydantic import TypeAdapter

from ...db.models import RoutineType
from ...enums import TaskType  # (fork)
from ...scheduler.cron import edit_updates, next_run_after
from ...scheduler.schedule_defaults import default_enabled, default_payload  # (fork)
from ...utils.model import to_resp
from ..deps import RepoDep
from ..human_only import GUARDED_TASK_TYPES, require_approval  # (fork)
from ..models import (
    RoutineSubmission,
    ScheduleCreateRequest,
    ScheduleListResponse,
    ScheduleResponse,
    ScheduleUpdateRequest,
)

if TYPE_CHECKING:
    from ...db.repo_types import ScheduleUpdates

logger = structlog.get_logger()

router = APIRouter(prefix="/schedules", tags=["schedules"])


def _require_for(request: Request, task_type: str) -> None:
    """(fork) 定时任务排的是受限类型的, 建、改、立即触发同直接提交."""
    if task_type in GUARDED_TASK_TYPES:
        require_approval(request, organize=task_type == TaskType.ORGANIZE)


@router.get("")
async def list_schedules(repo: RepoDep) -> ScheduleListResponse:
    items = await repo.list_schedules()
    return ScheduleListResponse(items=[to_resp(ScheduleResponse, s) for s in items], total=len(items))


@router.get("/schema")
async def get_schedule_schema() -> dict:
    return TypeAdapter(RoutineSubmission).json_schema()


@router.post("", status_code=201)
async def create_schedule(request: Request, req: ScheduleCreateRequest, repo: RepoDep) -> ScheduleResponse:
    _require_for(request, req.submission.type)  # (fork)
    if not croniter.is_valid(req.cron):
        raise HTTPException(status_code=422, detail="cron 表达式无效")

    next_run = next_run_after(req.cron, True, datetime.now(UTC))
    task_type = RoutineType(req.submission.type)
    payload = req.submission.model_dump(mode="json")
    payload = default_payload(task_type, payload, req.submission.model_fields_set)  # (fork)

    schedule = await repo.create_schedule(
        name=req.name,
        cron=req.cron,
        cron_local=True,
        task_type=task_type,
        payload=payload,
        enabled=req.enabled if req.enabled is not None else default_enabled(task_type),  # (fork)
        next_run=next_run,
    )
    logger.info("schedule created", schedule_id=schedule.id, name=req.name, cron=req.cron, task_type=task_type)
    return to_resp(ScheduleResponse, schedule)


@router.get("/{schedule_id}")
async def get_schedule(schedule_id: int, repo: RepoDep) -> ScheduleResponse:
    schedule = await repo.get_schedule(schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    return to_resp(ScheduleResponse, schedule)


@router.patch("/{schedule_id}")
async def update_schedule(  # (fork)
    request: Request, schedule_id: int, req: ScheduleUpdateRequest, repo: RepoDep
) -> ScheduleResponse:
    """修改名称、cron、启用状态与任务参数 (`submission`); 修改任务类型须删除后重建.

    cron 按本机时间理解并重算 next_run; 停用改为启用时同样从当前时间重算 next_run, 不补跑停用期间的触发.
    """
    schedule = await repo.get_schedule(schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")

    _require_for(request, schedule.task_type)  # (fork)
    fields = req.model_dump(exclude_unset=True, exclude={"submission"})
    updates = cast("ScheduleUpdates", fields)
    if "cron" in updates and not croniter.is_valid(updates["cron"]):
        raise HTTPException(status_code=422, detail="cron 表达式无效")
    if "submission" in req.model_fields_set:
        submission = req.submission
        if submission is None:
            raise HTTPException(status_code=422, detail="submission 不能为 null")
        if RoutineType(submission.type) != schedule.task_type:
            raise HTTPException(status_code=422, detail="任务类型不可修改, 须删除后重建")
        updates["payload"] = submission.model_dump(mode="json")

    updated = await repo.update_schedule(schedule_id, **edit_updates(schedule, updates))
    if updated is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    logger.info("schedule updated", schedule_id=schedule_id, fields=list(updates.keys()))
    return to_resp(ScheduleResponse, updated)  # (fork)


@router.delete("/{schedule_id}", status_code=204)
async def delete_schedule(schedule_id: int, repo: RepoDep):
    deleted = await repo.delete_schedule(schedule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    logger.info("schedule deleted", schedule_id=schedule_id)
    return Response(status_code=204)


@router.post("/{schedule_id}/trigger")
async def trigger_schedule(request: Request, schedule_id: int, repo: RepoDep) -> ScheduleResponse:  # (fork)
    """将 next_run 设置为当前时间, 由 cron 在下一个 tick 执行."""
    schedule = await repo.get_schedule(schedule_id)
    if schedule is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    _require_for(request, schedule.task_type)  # (fork)
    assert schedule.id is not None
    updated = await repo.update_schedule(schedule.id, next_run=datetime.now(UTC))
    assert updated is not None
    logger.info("schedule triggered manually", schedule_id=schedule_id)
    return to_resp(ScheduleResponse, updated)
