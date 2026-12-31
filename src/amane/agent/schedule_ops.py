from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from croniter import croniter
from pydantic import BaseModel, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.capabilities import Capability

from ..api.human_only import GUARDED_TASK_TYPES  # (fork)
from ..api.models.schedules import ScheduleResponse
from ..db.models import RoutineType, Schedule
from ..db.repo_types import ScheduleUpdates
from ..scheduler.cron import edit_updates, next_run_after
from ..scheduler.schedule_defaults import default_enabled, default_payload  # (fork)
from ..utils.model import to_resp
from .payload_schema import ROUTINE_SUBMISSION, RoutineSubmissionType
from .tools import TOOL_OK, AgentDeps, require_approval


class AgentScheduleUpdate(BaseModel):
    """只处理显式传入的字段."""

    name: str | None = None
    cron: str | None = None
    enabled: bool | None = None


class ScheduleSummary(BaseModel):
    """列表视图 (`list_schedules`): 不带 routine payload, 细节经 ``get_schedule`` 取."""

    id: int
    name: str | None
    cron: str
    task_type: RoutineType
    enabled: bool
    next_run: datetime | None


def _schedule_info(schedule: Schedule) -> ScheduleResponse:
    return to_resp(ScheduleResponse, schedule)


def _schedule_summary(schedule: Schedule) -> ScheduleSummary:
    assert schedule.id is not None
    return ScheduleSummary(
        id=schedule.id,
        name=schedule.name,
        cron=schedule.cron,
        task_type=schedule.task_type,
        enabled=schedule.enabled,
        next_run=schedule.next_run,
    )


def _gate(ctx: RunContext[AgentDeps], task_type: str, *, tool: str, detail: str) -> None:
    """(fork) 定时任务排的是受限类型的, 内置助理建、改、立即触发要用户批准 (外部通道按请求头另判)."""
    if task_type in GUARDED_TASK_TYPES:
        require_approval(ctx, sql=detail, tool=tool, extra={"task_type": str(task_type)})


def build_schedule_ops_capability() -> Capability[AgentDeps]:

    cap: Capability[AgentDeps] = Capability(
        id="schedule-ops",
        instructions=(
            "Cron expressions are interpreted in the server machine's local time (DST aware), not UTC. "
            "Changing the routine type or payload requires deleting the schedule and creating a new "
            "one: update_schedule only accepts name / cron / enabled."
        ),
    )

    @cap.tool
    async def list_schedules(ctx: RunContext[AgentDeps]) -> dict[str, object]:
        """List all routine schedules."""
        schedules = await ctx.deps.repo.list_schedules()
        result: dict[str, object] = {
            "items": [_schedule_summary(schedule).model_dump(mode="json") for schedule in schedules]
        }
        return result

    @cap.tool
    async def get_schedule(ctx: RunContext[AgentDeps], schedule_id: int) -> dict[str, object]:
        """Get one routine schedule by id."""
        schedule = await ctx.deps.repo.get_schedule(schedule_id)
        if schedule is None:
            return {"error": f"schedule {schedule_id} 不存在"}
        return _schedule_info(schedule).model_dump(mode="json")

    @cap.tool
    async def get_routine_submission_schema(
        ctx: RunContext[AgentDeps], submission_type: RoutineSubmissionType
    ) -> dict[str, Any]:
        """Return the accepted fields for one routine submission type."""
        return ROUTINE_SUBMISSION.schema(submission_type)

    @cap.tool
    async def create_schedule(
        ctx: RunContext[AgentDeps],
        cron: str,
        submission: dict[str, Any],
        name: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, object]:
        """Create a routine schedule; the `submission` shape comes from get_routine_submission_schema."""
        if not croniter.is_valid(cron):
            return {"error": "Invalid cron expression"}
        try:
            routine = ROUTINE_SUBMISSION.validate(submission)
        except ValidationError as exc:
            return ROUTINE_SUBMISSION.error(submission, exc)
        next_run = next_run_after(cron, True, datetime.now(UTC))
        task_type = RoutineType(routine.type)
        _gate(ctx, task_type, tool="create_schedule", detail=f"新建定时任务: {task_type.value}")  # (fork)
        schedule = await ctx.deps.repo.create_schedule(
            name=name,
            cron=cron,
            cron_local=True,
            task_type=task_type,
            payload=default_payload(task_type, routine.model_dump(mode="json"), submission),  # (fork)
            enabled=default_enabled(task_type) if enabled is None else enabled,  # (fork)
            next_run=next_run,
        )
        assert schedule.id is not None
        result: dict[str, object] = {"schedule_id": schedule.id}
        return result

    @cap.tool
    async def update_schedule(
        ctx: RunContext[AgentDeps], schedule_id: int, patch: AgentScheduleUpdate
    ) -> str | dict[str, object]:
        """Patch schedule name, cron (server local time), or enabled state."""
        current = await ctx.deps.repo.get_schedule(schedule_id)
        if current is None:
            return {"error": f"schedule {schedule_id} 不存在"}
        if not patch.model_fields_set:
            return {"error": "patch 为空"}
        detail = f"修改定时任务 id={schedule_id}"
        _gate(ctx, current.task_type, tool="update_schedule", detail=detail)  # (fork)

        updates: dict[str, object] = {}
        if "name" in patch.model_fields_set:
            updates["name"] = patch.name
        if "enabled" in patch.model_fields_set:
            if patch.enabled is None:
                return {"error": "enabled 不能为 null"}
            updates["enabled"] = patch.enabled
        if "cron" in patch.model_fields_set:
            if patch.cron is None:
                return {"error": "cron 不能为 null"}
            if not croniter.is_valid(patch.cron):
                return {"error": "Invalid cron expression"}
            updates["cron"] = patch.cron

        updated = await ctx.deps.repo.update_schedule(
            schedule_id, **edit_updates(current, cast(ScheduleUpdates, updates))
        )
        if updated is None:
            return {"error": f"schedule {schedule_id} 不存在"}
        return TOOL_OK

    @cap.tool
    async def trigger_schedule(ctx: RunContext[AgentDeps], schedule_id: int) -> str | dict[str, object]:
        """Mark a schedule due for execution on the next CronScheduler tick."""
        schedule = await ctx.deps.repo.get_schedule(schedule_id)
        if schedule is None:
            return {"error": f"schedule {schedule_id} 不存在"}
        detail = f"立即触发定时任务 id={schedule_id}"
        _gate(ctx, schedule.task_type, tool="trigger_schedule", detail=detail)  # (fork)
        assert schedule.id is not None
        updated = await ctx.deps.repo.update_schedule(schedule.id, next_run=datetime.now(UTC))
        if updated is None:
            return {"error": f"schedule {schedule_id} 不存在"}
        return TOOL_OK

    @cap.tool
    async def delete_schedule(ctx: RunContext[AgentDeps], schedule_id: int) -> str | dict[str, object]:
        """Delete a routine schedule.

        Tasks it already created keep running; only future triggers stop. Undoable under Data > Change history.
        """
        detail = f"删除定时任务 id={schedule_id}"
        require_approval(ctx, sql=detail, tool="delete_schedule", extra={"schedule_id": schedule_id})
        if not await ctx.deps.repo.delete_schedule(schedule_id):
            return {"error": f"schedule {schedule_id} 不存在"}
        return TOOL_OK

    return cap
