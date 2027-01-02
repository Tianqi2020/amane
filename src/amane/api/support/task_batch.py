"""按 ID 或与列表同形的 status/type 筛选."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime  # (fork)
from pathlib import Path

from fastapi import HTTPException

from ...db.models import (
    RETAINED_TASK_NOTE,
    RETAINED_TASK_TYPES,
    Task,
    TaskErrorKind,  # (fork)
    TaskGroupKind,
    TaskStatus,
    TaskType,
)
from ...db.repos.tasks import scrape_retained
from ...db.repository import Repository
from ...handlers.cloud115_stale import STALE_APPLY_MESSAGE, is_unreviewed_apply  # (fork)
from ...handlers.models import CacheKind
from ...observability import remove_task_dir
from ...scheduler.worker import CANCEL_ERROR
from ...sources import runtime as sources_runtime
from ...utils.collections import unique_ids
from ..models.tasks import TaskBatchAction, TaskBatchResponse, task_error_kind, task_retried_by  # (fork)

CancelRunning = Callable[..., Awaitable[bool]]  # (fork) 第二参数为可选的取消文案
#: (fork, Q614) 重试前的放行检查: 拿到的就是马上要重排的那些任务, 不放行时抛异常.
Authorize = Callable[[Sequence[Task]], None]

_CANCELABLE = frozenset({TaskStatus.QUEUED, TaskStatus.RUNNING})
_DELETABLE = frozenset({TaskStatus.DONE, TaskStatus.FAILED})
_RETRYABLE = frozenset({TaskStatus.FAILED})

_ACTION_STATUSES: dict[TaskBatchAction, frozenset[TaskStatus]] = {
    TaskBatchAction.CANCEL: _CANCELABLE,
    TaskBatchAction.DELETE: _DELETABLE,
    TaskBatchAction.RETRY: _RETRYABLE,
}


def _delete_note(retained: int, blocked_pending: int) -> str | None:
    """(fork) 批量清除留下记录的原因: 两种原因都在时都说."""
    notes = [RETAINED_TASK_NOTE] if retained else []
    if blocked_pending:
        notes.append(f"{blocked_pending} 条记录还有排队中或运行中的跟进任务, 等它们做完再清")
    return "; ".join(notes) or None


async def sources_live_since() -> datetime | None:
    """来源库开始实时记录刮削的时刻 (``SourcesStore.live_since``); 来源库没启用时为 ``None``. 批量清除判断刮削记录保留用."""
    store = sources_runtime.get_store()
    return await store.live_since() if store is not None else None


def is_translation_retry(task: Task) -> bool:
    """(fork) 完成但简介等字段翻译失败 (影片保留原文) 的刮削任务: 点名重试时按「重新翻译」处理."""
    return (
        task.type == TaskType.SCRAPE
        and task.status == TaskStatus.DONE
        and bool((task.result or {}).get("translation_failed"))
    )


def _translation_retry_payload(task: Task) -> dict[str, object]:
    """(fork) 重新翻译沿用原载荷, 但复用各站快照与已成功的译文: 只重抓翻译, 不重新抓站 (失败的译文不进缓存, 会重译).

    只补译, 不链自动整理 (整理只由用户本人发起), 与请求组上的「重试翻译」一致.
    """
    return {
        **(task.payload or {}),
        "use_cache": sorted(kind.value for kind in (CacheKind.metadata, CacheKind.trans)),
        "no_organize": True,
    }


def _intersect_statuses(requested: Sequence[TaskStatus] | None, allowed: frozenset[TaskStatus]) -> list[TaskStatus]:
    if requested is None:
        return list(allowed)
    return [status for status in requested if status in allowed]


def cleanup_task_artifacts(task: Task, log_dir: Path) -> None:
    """任务产物全部位于 ``task_dir_for``, 按 id 整体删除."""
    if task.id is not None:
        remove_task_dir(log_dir, task.id)


async def _cancel_running(  # (fork)
    cancel_task: CancelRunning, repo: Repository, tasks: Sequence[Task], cancel_error: str = CANCEL_ERROR
) -> int:
    """取消失败的记录为 failed (``cancel_error``, 缺省用户取消); 不覆盖已终态."""
    affected = 0
    for task in tasks:
        if task.id is None:
            continue
        # (fork)
        cancelled = await (cancel_task(task.id) if cancel_error == CANCEL_ERROR else cancel_task(task.id, cancel_error))
        if cancelled or await repo.fail_running_task(task.id, error=cancel_error):
            affected += 1
    return affected


async def task_batch_scope(
    repo: Repository,
    action: TaskBatchAction,
    statuses: Sequence[TaskStatus] | None,
    task_types: Sequence[TaskType] | None,
) -> list[int]:
    """(fork) 按状态 / 类型筛选的批量操作现在会涉及的任务 id."""
    effective = _intersect_statuses(statuses, _ACTION_STATUSES[action])
    if not effective:
        return []
    found = await repo.find_tasks(statuses=effective, task_types=task_types)
    return [task.id for task in found if task.id is not None]


async def execute_task_batch(
    *,
    action: TaskBatchAction,
    repo: Repository,
    cancel_task: CancelRunning,
    log_dir: Path,
    task_ids: Sequence[int] | None,
    statuses: Sequence[TaskStatus] | None,
    task_types: Sequence[TaskType] | None,
    cancel_error: str = CANCEL_ERROR,  # (fork) 系统取消时由路由传入「已由系统取消（原因）」
    group_id: int | None = None,  # (fork) 筛选时只动这个请求分组
    include_descendants: bool = False,  # (fork) 按 id 取消时连同排队 / 运行中的后续任务
    seen_ids: Sequence[int] | None = None,  # (fork) 筛选时只动这些 (用户看到的那一批)
    authorize: Authorize | None = None,  # (fork, Q614) 只在 RETRY 时调
) -> TaskBatchResponse:
    """有 ``task_ids`` 则精确匹配, 否则按状态/类型筛选; CANCEL 区分 queued/running."""
    allowed = _ACTION_STATUSES[action]
    if task_ids is not None:
        ids = unique_ids(task_ids)
        found = await repo.find_tasks(task_ids=ids)
        missing = len(ids) - len(found)
        if include_descendants and action == TaskBatchAction.CANCEL:  # (fork)
            extra = await repo.pending_descendant_ids(task.id for task in found if task.id is not None)
            known = {task.id for task in found}
            found = [*found, *await repo.find_tasks(task_ids=[tid for tid in extra if tid not in known])]
        return await _apply_found(
            action=action,
            repo=repo,
            cancel_task=cancel_task,
            log_dir=log_dir,
            found=found,
            missing=missing,
            cancel_error=cancel_error,  # (fork)
            retain_scrapes=False,  # 按 id 点名删除是用户手动指认的, 不拦 (界面的单条删除走这里)
            authorize=authorize,
        )

    effective = _intersect_statuses(statuses, allowed)
    if not effective:
        return TaskBatchResponse()

    # CANCEL 区分 queued / running
    if action == TaskBatchAction.CANCEL and seen_ids is None:  # (fork)
        queued_n = 0
        if TaskStatus.QUEUED in effective:
            # (fork)
            queued_n = await repo.fail_queued_tasks(error=cancel_error, task_types=task_types, group_id=group_id)
        running: list[Task] = []
        if TaskStatus.RUNNING in effective:
            running = await repo.find_tasks(statuses=[TaskStatus.RUNNING], task_types=task_types, group_id=group_id)
        running_n = await _cancel_running(cancel_task, repo, running, cancel_error) if running else 0
        if group_id is not None and TaskStatus.QUEUED in effective:
            # (fork) 按请求取消: 在跑的任务若在两步之间刚好完成, 会往同组派生排队的后继; 再扫一遍收掉.
            queued_n += await repo.fail_queued_tasks(error=cancel_error, task_types=task_types, group_id=group_id)
        return TaskBatchResponse(affected=queued_n + running_n)

    found = await repo.find_tasks(statuses=effective, task_types=task_types, group_id=group_id)
    if seen_ids is not None:  # (fork)
        listed = set(seen_ids)
        found = [task for task in found if task.id in listed]
    return await _apply_found(
        action=action,
        repo=repo,
        cancel_task=cancel_task,
        log_dir=log_dir,
        found=found,
        missing=0,
        cancel_error=cancel_error,  # (fork)
        retain_scrapes=True,  # 按状态 / 类型筛选的批量清除: 刮削类任务记录暂时保留
        authorize=authorize,
    )


async def _apply_found(
    *,
    action: TaskBatchAction,
    repo: Repository,
    cancel_task: CancelRunning,
    log_dir: Path,
    found: Sequence[Task],
    missing: int,
    retain_scrapes: bool,  # (fork)
    cancel_error: str = CANCEL_ERROR,
    authorize: Authorize | None = None,
) -> TaskBatchResponse:
    allowed = _ACTION_STATUSES[action]
    eligible = [
        task
        for task in found
        if task.status in allowed or (action == TaskBatchAction.RETRY and is_translation_retry(task))  # (fork)
    ]
    retained = 0
    kept_translation_failed = 0  # (fork)
    if action == TaskBatchAction.DELETE and retain_scrapes:
        # 按筛选批量清除: 来源库启用前、还没补进来源库的刮削类任务记录保留 (补全要用各站结果补抓取时间), 见
        # ``retained_scrapes``. 点名删除不受影响.
        backfilled_at = await repo.last_backfill_started_at()
        live_since = await sources_live_since()
        held = [
            task
            for task in eligible
            if task.type in RETAINED_TASK_TYPES and scrape_retained(task, backfilled_at, live_since)
        ]
        if held:
            held_ids = {id(task) for task in held}
            retained = len(held)
            eligible = [task for task in eligible if id(task) not in held_ids]
        # (fork) 翻译失败 (影片仍是原文) 的刮削任务: 失败只记在任务结果里, 清掉后补译入口就看不见了, 留下.
        failed = await repo.translation_failed_task_ids(
            task.id for task in eligible if task.type == TaskType.SCRAPE and task.id is not None
        )
        if failed:
            kept_translation_failed = len(failed)
            eligible = [task for task in eligible if task.id not in failed]
    skipped = len(found) - len(eligible) - retained - kept_translation_failed

    if action == TaskBatchAction.CANCEL:
        queued_ids = [task.id for task in eligible if task.status == TaskStatus.QUEUED and task.id is not None]
        running = [task for task in eligible if task.status == TaskStatus.RUNNING]
        affected = 0
        if queued_ids:
            affected += await repo.fail_queued_tasks(error=cancel_error, task_ids=queued_ids)  # (fork)
        if running:
            affected += await _cancel_running(cancel_task, repo, running, cancel_error)  # (fork)
        return TaskBatchResponse(affected=affected, skipped=skipped, skipped_status=skipped, missing=missing)

    if action == TaskBatchAction.DELETE:
        ids = [task.id for task in eligible if task.id is not None]
        deleted = await repo.delete_tasks(ids)
        if deleted:  # (fork)
            # 组里的任务全删光后组行也不留 (零散 / 系统任务组按天分组, 当天再有任务时重建).
            # 只清本次删除涉及的组: 全表扫描会误删刚建好、任务还没入队的组.
            await repo.prune_empty_task_groups({task.group_id for task in eligible if task.group_id is not None})
        leftover_ids: set[int] = set()
        if deleted and deleted < len(ids):
            leftover_ids = {task.id for task in await repo.find_tasks(task_ids=ids) if task.id is not None}
        if deleted:
            for task in eligible:
                if task.id is not None and task.id not in leftover_ids:
                    cleanup_task_artifacts(task, log_dir)
        # 有集合外后裔的行被跳过, 计入 skipped (与 status 不合格的 skipped 相加).
        blocked = len(eligible) - deleted
        blocked_pending = blocked_failed = 0
        if blocked:
            # 没删掉的都被后裔保护; 有排队/运行中后裔的算「没做完」, 有失败后裔的算「有失败」, 其余 (后裔都已完成, 只是不在
            # 本次范围内, 如被保留的刮削类任务) 单列, 绝不算进失败.
            counts = await repo.descendant_counts(task.id for task in await repo.find_tasks(task_ids=ids) if task.id)
            blocked_pending = sum(1 for pending, _ in counts.values() if pending)
            blocked_failed = sum(1 for pending, failed in counts.values() if not pending and failed)
        return TaskBatchResponse(
            affected=deleted,
            skipped=skipped + blocked + retained + kept_translation_failed,
            skipped_status=skipped,
            skipped_pending_descendants=blocked_pending,
            skipped_failed_descendants=blocked_failed,
            skipped_other_descendants=blocked - blocked_pending - blocked_failed,
            skipped_retained=retained,
            skipped_translation_failed=kept_translation_failed,  # (fork)
            note=_delete_note(retained, blocked_pending),  # (fork)
            missing=missing,
        )

    # (fork) 对象已不存在的永久性失败重试必然再失败, 已经重试过的不再重复克隆: 都跳过, 前者单独报数.
    permanent = [
        task
        for task in eligible
        if task_error_kind(task) in (TaskErrorKind.TARGET_MISSING, TaskErrorKind.PREVIEW_EXPIRED)
    ]
    already = [task for task in eligible if task_retried_by(task) is not None and task not in permanent]
    skipped_ids = {id(task) for task in (*permanent, *already)}
    eligible = [task for task in eligible if id(task) not in skipped_ids]
    skipped += len(already)
    # (fork, R-94) 没记用户看过清单的 115 整理任务不许重试; 选中的全是它就回 409, 混在批量里就跳过并说明
    stale = [task for task in eligible if is_unreviewed_apply(task.type, task.payload)]
    if stale:
        if len(stale) == len(eligible):
            raise HTTPException(status_code=409, detail=STALE_APPLY_MESSAGE)
        eligible = [task for task in eligible if not is_unreviewed_apply(task.type, task.payload)]
    if authorize is not None:  # (fork, Q614) 建组、写任何东西之前
        authorize(eligible)
    # (fork) 克隆放回原任务所在的请求组 (克隆仍是无根裸任务, 不复用原链); 原任务没有组时才新建一个 RETRY 组.
    by_group: dict[int | None, list[Task]] = {}
    for task in eligible:
        by_group.setdefault(task.group_id, []).append(task)
    new_ids: list[int] = []
    for group_id, tasks in by_group.items():
        if group_id is None:
            group = await repo.create_task_group(TaskGroupKind.RETRY, "", {"retried": len(tasks)})
            group_id = group.id
        overrides = {task.id: _translation_retry_payload(task) for task in tasks if is_translation_retry(task)}
        created = await repo.retry_tasks(tasks, group_id=group_id, payloads=overrides)
        new_ids.extend(task.id for task in created if task.id is not None)
    return TaskBatchResponse(
        affected=len(new_ids),
        skipped=skipped + len(permanent) + len(stale),  # (fork)
        skipped_status=skipped,
        skipped_permanent=len(permanent),
        skipped_unreviewed=len(stale),
        missing=missing,
        submitted=len(new_ids),
        task_ids=new_ids,
        note=STALE_APPLY_MESSAGE if stale else None,  # (fork)
    )
