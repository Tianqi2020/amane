"""任务页的请求分组: 列表 / 总览 / 组内任务 / 按组清除."""

import asyncio
from pathlib import Path
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Body, HTTPException, Query

from ...db.models import RETAINED_TASK_NOTE, TaskGroup, TaskGroupKind, TaskGroupStatus, TaskStatus, TaskType
from ...db.repos.task_groups import StatusCounts, TaskGroupStats, TaskPhase
from ...observability import remove_task_dir
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.task_groups import (
    TaskGroupClearGroup,
    TaskGroupClearRequest,
    TaskGroupClearResponse,
    TaskGroupClearScope,
    TaskGroupCounts,
    TaskGroupItem,
    TaskGroupListResponse,
    TaskGroupPhases,
    TaskGroupTaskListResponse,
    TaskGroupTypeCount,
    TaskOverviewResponse,
)
from ..models.tasks import TaskListItem
from ..support.task_batch import sources_live_since
from .tasks import _decorate_tasks

logger = structlog.get_logger()

router = APIRouter(prefix="/task-groups", tags=["task-groups"])


def _remove_task_dirs(log_dir: Path, task_ids: list[int]) -> None:
    for task_id in task_ids:
        remove_task_dir(log_dir, task_id)


def _counts(c: StatusCounts) -> TaskGroupCounts:
    return TaskGroupCounts(
        queued=c.queued, running=c.running, done=c.done, failed=c.failed, cancelled=c.cancelled, retried=c.retried
    )


def _item(
    group: TaskGroup,
    stats: TaskGroupStats,
    *,
    worker_paused: bool,
    organize_held: bool = False,
    awaiting_review: int = 0,
    translation_failed: int = 0,
    rescue_failed: int = 0,  # (fork)
) -> TaskGroupItem:
    assert group.id is not None
    phases = stats.phases
    return TaskGroupItem(
        id=group.id,
        kind=group.kind,
        title=group.title,
        params=group.params or {},
        status=TaskGroupStatus.ACTIVE if stats.total.remaining > 0 else TaskGroupStatus.FINISHED,
        created_at=group.created_at,
        archived=group.archived_at is not None,  # (fork)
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
        # 整理在等放行: worker 暂停, 或整理类型被闸门挡住 (worker.held_types), 且组内有排队的整理.
        organize_waiting=(worker_paused or organize_held) and phases[TaskPhase.ORGANIZE].queued > 0,
        awaiting_review=awaiting_review,
        translation_failed=translation_failed,
        rescue_failed=rescue_failed,  # (fork)
        active_types=[  # (fork)
            TaskGroupTypeCount(type=task_type, queued=c.queued, running=c.running)
            for task_type, c in sorted(stats.by_type.items(), key=lambda kv: (-kv[1].remaining, kv[0].value))
            if c.remaining > 0
        ],
    )


@router.get("")
async def list_task_groups(
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    status: Annotated[list[TaskGroupStatus] | None, Query(description="按组状态筛选 (可多选)")] = None,
    kind: Annotated[list[TaskGroupKind] | None, Query(description="按来源筛选 (可多选)")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_archived: Annotated[bool, Query(description="(fork) 同时列出已清除 (归档) 的请求")] = False,
) -> TaskGroupListResponse:
    """一次请求一行. 进行中的排前面, 其后按创建时间倒序; 没有任务的组不列出."""
    groups, total = await repo.list_task_groups(
        statuses=status, kinds=kind, limit=limit, offset=offset, include_archived=include_archived
    )
    stats = await repo.task_group_stats([g.id for g in groups if g.id is not None])
    paused = runtime.worker.is_paused
    held = TaskType.ORGANIZE in config.hot.worker.held_types
    group_ids = [g.id for g in groups if g.id is not None]
    reviews = await repo.pending_review_counts_by_group(group_ids)
    translation_failed = await repo.translation_failed_counts_by_group(group_ids)
    rescue_failed = await repo.rescue_failed_counts_by_group(group_ids)  # (fork)
    return TaskGroupListResponse(
        items=[
            _item(
                g,
                stats[g.id],
                worker_paused=paused,
                organize_held=held,
                awaiting_review=reviews.get(g.id, 0),
                translation_failed=translation_failed.get(g.id, 0),
                rescue_failed=rescue_failed.get(g.id, 0),  # (fork)
            )
            for g in groups
            if g.id is not None
        ],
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


async def _clear_groups(
    repo: RepoDep, config: ConfigDep, group_ids: list[int] | None, *, include_failed: bool
) -> TaskGroupClearResponse:
    """按任务清除这些组 (``None`` = 全部); 批量与单条清除共用."""
    response = TaskGroupClearResponse()
    emptied: list[int] = []
    archivable: list[int] = []  # (fork)
    live_since = await sources_live_since()  # (fork) 来源库启用前的刮削记录才留给回填
    for group_id in await repo.groups_with_tasks(group_ids):
        outcome = await repo.clear_group_tasks(group_id, include_failed=include_failed, live_since=live_since)
        # 记录目录按任务号清: 批量放到线程里做, 不阻塞事件循环.
        await asyncio.to_thread(_remove_task_dirs, config.cold.log_dir, outcome.deleted_ids)
        # 被后裔保护留下的行: 有排队 / 运行中后裔的算「后续未完成」, 有失败后裔的算「后续有失败」, 其余
        # (后裔都已完成但在组外, 如被别的组共享的任务) 单列「后续在其他组」, 绝不算进失败.
        counts = await repo.descendant_counts(outcome.protected_ids)
        kept_pending = sum(1 for pending, _ in counts.values() if pending)
        kept_failed = sum(1 for pending, failed in counts.values() if not pending and failed)
        kept_other = len(outcome.protected_ids) - kept_pending - kept_failed
        response.deleted_tasks += outcome.deleted
        response.skipped_status += outcome.kept_status
        response.skipped_pending_descendants += kept_pending
        response.skipped_failed_descendants += kept_failed
        response.skipped_other_group_descendants += kept_other
        response.skipped_retained += outcome.kept_retained
        response.skipped_translation_failed += outcome.kept_translation_failed  # (fork)
        done = outcome.remaining == 0
        # (fork) 组里剩下的全是有意保留的 (刮削类记录 / 翻译失败 / 后续都已完成但在组外), 没有排队 / 运行中 /
        # 失败, 也没有后续未完成或有失败的行: 请求已经结束, 组标成已归档, 任务与组行都留着.
        archived = (
            not done
            and outcome.kept_status == 0
            and kept_pending == 0
            and kept_failed == 0
            and outcome.kind is not None
        )
        if done:
            emptied.append(group_id)
            response.cleared += 1
        elif archived:
            archivable.append(group_id)
        else:
            response.skipped += 1
        if outcome.deleted or outcome.remaining:
            response.groups.append(
                TaskGroupClearGroup(
                    group_id=group_id,
                    deleted=outcome.deleted,
                    skipped_status=outcome.kept_status,
                    skipped_pending_descendants=kept_pending,
                    skipped_failed_descendants=kept_failed,
                    skipped_other_group_descendants=kept_other,
                    skipped_retained=outcome.kept_retained,
                    skipped_translation_failed=outcome.kept_translation_failed,  # (fork)
                    removed=done,
                    archived=archived,  # (fork)
                )
            )
    await repo.prune_empty_task_groups(emptied)
    response.archived = await repo.archive_task_groups(archivable)  # (fork) 只计这次新归档的
    if response.skipped_retained:
        response.note = RETAINED_TASK_NOTE
    logger.info(
        "task groups cleared",
        cleared=response.cleared,
        archived=response.archived,
        skipped=response.skipped,
        deleted_tasks=response.deleted_tasks,
    )
    return response


@router.get("/clear/scope")
async def clear_task_groups_scope(repo: RepoDep) -> TaskGroupClearScope:
    """(fork) 全部清除现在会涉及的分组; 提交时作 ``group_ids`` 带回."""
    return TaskGroupClearScope(group_ids=await repo.groups_with_tasks())


@router.post("/clear")
async def clear_task_groups(
    req: Annotated[TaskGroupClearRequest, Body(...)], repo: RepoDep, config: ConfigDep
) -> TaskGroupClearResponse:
    """按任务清除各组里已完成 (及已取消) 的任务; 失败的留下 (``include_failed`` 时一并清).

    排队 / 运行中的任务绝不删. 有后续任务没清掉的行沿用单任务清除的后裔保护, 并按原因汇总.
    组清空后删组行; 零散任务组与历史组同样按任务清. 清完只剩有意保留的任务 (刮削类记录 / 翻译失败) 的组归档
    (任务与组行保留, 默认列表不再显示).
    """
    return await _clear_groups(repo, config, req.group_ids, include_failed=req.include_failed)


@router.post("/{group_id}/clear")
async def clear_task_group(
    group_id: int,
    repo: RepoDep,
    config: ConfigDep,
    include_failed: Annotated[bool, Query(description="同时清掉失败的任务")] = True,  # (fork)
) -> TaskGroupClearResponse:
    """(fork) 清除单个已结束的请求: 规则与批量清除相同 (保留 / 归档 / 后裔保护); 仍有排队 / 运行中任务的请求返回 409."""
    if await repo.get_task_group(group_id) is None:
        raise HTTPException(status_code=404, detail="任务分组不存在")
    stats = await repo.task_group_stats([group_id])
    if stats[group_id].total.remaining > 0:
        raise HTTPException(status_code=409, detail="请求还在进行中, 不能清除")
    return await _clear_groups(repo, config, [group_id], include_failed=include_failed)


@router.get("/{group_id}")
async def get_task_group(group_id: int, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep) -> TaskGroupItem:
    group = await repo.get_task_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="任务分组不存在")
    stats = await repo.task_group_stats([group_id])
    reviews = await repo.pending_review_counts_by_group([group_id])
    translation_failed = await repo.translation_failed_counts_by_group([group_id])
    rescue_failed = await repo.rescue_failed_counts_by_group([group_id])  # (fork)
    return _item(
        group,
        stats[group_id],
        worker_paused=runtime.worker.is_paused,
        organize_held=TaskType.ORGANIZE in config.hot.worker.held_types,
        awaiting_review=reviews.get(group_id, 0),
        translation_failed=translation_failed.get(group_id, 0),
        rescue_failed=rescue_failed.get(group_id, 0),  # (fork)
    )


@router.get("/{group_id}/tasks")
async def list_task_group_tasks(
    group_id: int,
    repo: RepoDep,
    status: Annotated[list[TaskStatus] | None, Query(description="按任务状态筛选 (可多选)")] = None,
    phase: Annotated[TaskPhase | None, Query(description="按阶段筛选")] = None,
    view: Annotated[
        Literal["films", "all"], Query(description="films: 每部片一行 (刮削派生的后继折进该行); all: 组内全部任务")
    ] = "films",
    translation_failed: Annotated[bool, Query(description="只列翻译失败 (影片仍是原文) 的刮削任务")] = False,
    rescue_failed: Annotated[bool, Query(description="(fork) 只列记过未解决的兜底站失败的任务")] = False,
    has_warnings: Annotated[bool, Query(description="(fork) 只列做完但有问题的任务")] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskGroupTaskListResponse:
    if await repo.get_task_group(group_id) is None:
        raise HTTPException(status_code=404, detail="任务分组不存在")
    tasks, total = await repo.list_group_tasks(
        group_id,
        statuses=status,
        phase=phase,
        films_only=view == "films",
        translation_failed=translation_failed,
        rescue_failed=rescue_failed,  # (fork)
        has_warnings=has_warnings,  # (fork)
        limit=limit,
        offset=offset,
    )
    return TaskGroupTaskListResponse(items=await _decorate_tasks(repo, tasks, TaskListItem), total=total)
