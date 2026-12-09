"""任务页的请求分组: 列表 / 总览 / 组内任务 / 按组清除."""

from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Body, HTTPException, Query

from ...db.models import TaskGroup, TaskGroupKind, TaskGroupStatus, TaskStatus
from ...db.repos.task_groups import StatusCounts, TaskGroupStats, TaskPhase
from ...observability import remove_task_dir
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.task_groups import (
    TaskGroupClearRequest,
    TaskGroupClearResponse,
    TaskGroupCounts,
    TaskGroupItem,
    TaskGroupListResponse,
    TaskGroupPhases,
    TaskGroupTaskListResponse,
    TaskOverviewResponse,
)
from ..models.tasks import TaskListItem
from .tasks import _decorate_tasks

logger = structlog.get_logger()

router = APIRouter(prefix="/task-groups", tags=["task-groups"])


def _counts(c: StatusCounts) -> TaskGroupCounts:
    return TaskGroupCounts(queued=c.queued, running=c.running, done=c.done, failed=c.failed)


def _item(group: TaskGroup, stats: TaskGroupStats, *, worker_paused: bool) -> TaskGroupItem:
    assert group.id is not None
    phases = stats.phases
    return TaskGroupItem(
        id=group.id,
        kind=group.kind,
        title=group.title,
        params=group.params or {},
        status=TaskGroupStatus.ACTIVE if stats.total.remaining > 0 else TaskGroupStatus.FINISHED,
        created_at=group.created_at,
        total=stats.total.total,
        counts=_counts(stats.total),
        percent=stats.percent,
        phases=TaskGroupPhases(
            scrape=_counts(phases[TaskPhase.SCRAPE]),
            organize=_counts(phases[TaskPhase.ORGANIZE]),
            actor=_counts(phases[TaskPhase.ACTOR]),
            other=_counts(phases[TaskPhase.OTHER]),
        ),
        eta_seconds=stats.eta_seconds,
        # 没有可靠的「整理闸门」状态: 只在 worker 暂停且组内有排队整理时, 才判定整理在等放行.
        organize_waiting=worker_paused and phases[TaskPhase.ORGANIZE].queued > 0,
    )


@router.get("")
async def list_task_groups(
    repo: RepoDep,
    runtime: RuntimeDep,
    status: Annotated[list[TaskGroupStatus] | None, Query(description="按组状态筛选 (可多选)")] = None,
    kind: Annotated[list[TaskGroupKind] | None, Query(description="按来源筛选 (可多选)")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskGroupListResponse:
    """一次请求一行. 进行中的排前面, 其后按创建时间倒序; 没有任务的组不列出."""
    groups, total = await repo.list_task_groups(statuses=status, kinds=kind, limit=limit, offset=offset)
    stats = await repo.task_group_stats([g.id for g in groups if g.id is not None])
    paused = runtime.worker.is_paused
    return TaskGroupListResponse(
        items=[_item(g, stats[g.id], worker_paused=paused) for g in groups if g.id is not None],
        total=total,
        worker_paused=paused,
    )


@router.get("/overview")
async def get_task_overview(repo: RepoDep, runtime: RuntimeDep) -> TaskOverviewResponse:
    overview = await repo.task_overview()
    return TaskOverviewResponse(
        scrape=overview.scrape,
        organize=overview.organize,
        actor=overview.actor,
        active_groups=overview.active_groups,
        worker_paused=runtime.worker.is_paused,
    )


@router.post("/clear")
async def clear_task_groups(
    req: Annotated[TaskGroupClearRequest, Body(...)], repo: RepoDep, config: ConfigDep
) -> TaskGroupClearResponse:
    """清除整组都完成的分组 (连同组内任务); 仍有排队 / 运行中 (默认也含失败) 任务的组跳过.

    组内个别任务因后继在组外 (被别的组共享的演员资料任务) 没能删掉时, 该组整体算跳过并保留剩余任务.
    """
    ready, blocked = await repo.cleared_candidate_groups(req.group_ids, include_failed=req.include_failed)
    cleared = 0
    skipped = len(blocked)
    deleted_total = 0
    for group_id in ready:
        ids = await repo.group_task_ids(group_id)
        deleted = await repo.delete_tasks(ids)
        survivors = set(await repo.group_task_ids(group_id)) if deleted < len(ids) else set()
        # 记录目录以任务号命名: 行已删的按任务号清产物.
        for task_id in ids:
            if task_id not in survivors:
                remove_task_dir(config.cold.log_dir, task_id)
        deleted_total += deleted
        if survivors:
            skipped += 1
        else:
            cleared += 1
    await repo.prune_empty_task_groups(ready)
    logger.info("task groups cleared", cleared=cleared, skipped=skipped, deleted_tasks=deleted_total)
    return TaskGroupClearResponse(cleared=cleared, skipped=skipped, deleted_tasks=deleted_total)


@router.get("/{group_id}")
async def get_task_group(group_id: int, repo: RepoDep, runtime: RuntimeDep) -> TaskGroupItem:
    group = await repo.get_task_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="任务分组不存在")
    stats = await repo.task_group_stats([group_id])
    return _item(group, stats[group_id], worker_paused=runtime.worker.is_paused)


@router.get("/{group_id}/tasks")
async def list_task_group_tasks(
    group_id: int,
    repo: RepoDep,
    status: Annotated[list[TaskStatus] | None, Query(description="按任务状态筛选 (可多选)")] = None,
    phase: Annotated[TaskPhase | None, Query(description="按阶段筛选")] = None,
    view: Annotated[
        Literal["films", "all"], Query(description="films: 每部片一行 (刮削派生的后继折进该行); all: 组内全部任务")
    ] = "films",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskGroupTaskListResponse:
    if await repo.get_task_group(group_id) is None:
        raise HTTPException(status_code=404, detail="任务分组不存在")
    tasks, total = await repo.list_group_tasks(
        group_id, statuses=status, phase=phase, films_only=view == "films", limit=limit, offset=offset
    )
    return TaskGroupTaskListResponse(items=await _decorate_tasks(repo, tasks, TaskListItem), total=total)
