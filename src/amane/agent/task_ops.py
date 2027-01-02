"""不代为执行; 只入队 / 取消 / 重试."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from pydantic_ai import RunContext
from pydantic_ai.capabilities import Capability

from ..api.human_only import GUARDED_TASK_TYPES, syncs_nfo
from ..api.support.task_resolve import resolve_submission
from ..db.models import TaskStatus, TaskType
from ..db.repos.task_transient import ORGANIZE_DROPPED_KEY, announce_organize_dropped, without_organize  # (fork)
from ..enum_text import enum_text  # (fork)
from ..handlers.cloud115_stale import STALE_APPLY_MESSAGE, is_unreviewed_apply
from ..scheduler.worker import CANCEL_ERROR
from .payload_schema import TASK_SUBMISSION, TaskSubmissionType
from .tools import TOOL_OK, AgentDeps, nfo_sync_enabled, require_approval


def _gate(
    ctx: RunContext[AgentDeps], task_type: TaskType, payload: Any, *, tool: str, detail: str
) -> dict[str, Any] | None:
    """内置助理排受限类型或会同步 NFO 的任务: 整理一律不代发, 其余逐次要用户批准. 外部通道按请求头另判."""
    guarded = task_type in GUARDED_TASK_TYPES or (nfo_sync_enabled(ctx.deps) and syncs_nfo(task_type, payload))
    if not guarded or ctx.deps.external:
        return None
    if task_type == TaskType.ORGANIZE:
        return {"error": "整理只能由用户本人在软件里发起"}
    require_approval(ctx, sql=detail, tool=tool, extra={"task_type": str(task_type)})
    return None


def build_task_ops_capability() -> Capability[AgentDeps]:
    cap: Capability[AgentDeps] = Capability(
        id="task-ops",
        instructions=(
            "Prefer the domain enqueue tools (enqueue_scrape / enqueue_actor_scrape / "
            "enqueue_library_refresh) when one covers the request; submit_task is the unified "
            "surface for the rest and does not execute work inline."
        ),
    )

    @cap.tool
    async def get_task_submission_schema(
        ctx: RunContext[AgentDeps], submission_type: TaskSubmissionType
    ) -> dict[str, Any]:
        """Return the accepted fields for one task submission type."""
        return TASK_SUBMISSION.schema(submission_type)

    @cap.tool
    async def submit_task(ctx: RunContext[AgentDeps], submission: dict[str, Any]) -> dict[str, Any]:
        """Enqueue a task; the body shape comes from get_task_submission_schema."""
        try:
            req = TASK_SUBMISSION.validate(submission)
            task_type, payload = await resolve_submission(req, ctx.deps.repo)
        except ValidationError as exc:
            return TASK_SUBMISSION.error(submission, exc)
        except HTTPException as exc:
            return {"error": str(exc.detail)}
        except ValueError as exc:
            return {"error": str(exc)}
        if refused := _gate(ctx, task_type, payload, tool="submit_task", detail=f"提交任务: {task_type.value}"):
            return refused
        task = await ctx.deps.repo.create_task(task_type=task_type, payload=payload)
        assert task.id is not None
        return {"task_id": task.id}

    @cap.tool
    async def cancel_task(ctx: RunContext[AgentDeps], task_id: int) -> str | dict[str, Any]:
        """Cancel a queued or running task; report when the state moved first."""
        task = await ctx.deps.repo.get_task(task_id)
        if task is None:
            return {"error": f"task {task_id} 不存在"}
        if task.status == TaskStatus.QUEUED:
            if await ctx.deps.repo.fail_queued_tasks(error=CANCEL_ERROR, task_ids=[task_id]):
                return TOOL_OK
            # 读取后被认领: 重读后按运行中取消, 不能把排队标记失败当作已停止.
            latest = await ctx.deps.repo.get_task(task_id)
            if latest is None:
                return {"error": f"task {task_id} 不存在"}
            if latest.status != TaskStatus.RUNNING:
                return {"error": f"任务状态为「{enum_text(latest.status)}」, 未取消"}
            task = latest
        if task.status == TaskStatus.RUNNING:
            cancel_fn = ctx.deps.bridge.cancel_running_task
            if cancel_fn is not None and await cancel_fn(task_id):
                return TOOL_OK
            if await ctx.deps.repo.fail_running_task(task_id, error=CANCEL_ERROR):
                return TOOL_OK
            return {"error": "任务已结束, 未取消"}
        return {"error": f"无法取消状态为「{enum_text(task.status)}」的任务"}

    @cap.tool
    async def retry_task(ctx: RunContext[AgentDeps], task_id: int) -> dict[str, Any]:
        """Retry a failed task by enqueueing a new one with the same type/payload."""
        task = await ctx.deps.repo.get_task(task_id)
        if task is None:
            return {"error": f"task {task_id} 不存在"}
        if task.status != TaskStatus.FAILED:
            return {"error": "仅失败任务可重试"}
        if is_unreviewed_apply(task.type, task.payload):  # (fork, R-94)
            return {"error": STALE_APPLY_MESSAGE}
        detail = f"重试任务 id={task_id}: {task.type.value}"
        if refused := _gate(ctx, task.type, task.payload, tool="retry_task", detail=detail):
            return refused
        # (fork) 重试不带整理, 同页面上的「重试」.
        dropped = without_organize(task.type, task.payload)
        payload = dropped or {k: v for k, v in (task.payload or {}).items() if k != ORGANIZE_DROPPED_KEY}
        new_task = await ctx.deps.repo.create_task(task_type=task.type, payload=payload, priority=task.priority)
        assert new_task.id is not None
        if dropped is not None:
            announce_organize_dropped(new_task.id, dropped)
        return {"task_id": new_task.id}

    return cap
