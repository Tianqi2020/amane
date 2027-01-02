import asyncio  # (fork)
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime  # (fork)
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException, Query, Request  # (fork)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, TypeAdapter

from ...app.resume import ResumeOutcome, discard_all, restart_unfinished, summarize_unfinished
from ...config.manager import ConfigManager
from ...db import MediaFile, Repository
from ...db.models import (  # (fork)
    RESULT_REDO_KEY,
    TASK_CANCEL_ERROR,
    SortOrder,
    Task,
    TaskGroupKind,
    TaskSortField,
    TaskStatus,
    TaskType,
    system_cancel_error,
)
from ...db.repos.task_transient import without_organize  # (fork)
from ...db.repos.tasks import ChainCounts  # (fork)
from ...error_text import DETAIL_KEY as ERROR_DETAIL_KEY  # (fork)
from ...handlers import DISABLED_MESSAGE, ActorScrapePayload, RefreshPayload, ScrapePayload
from ...handlers.models import CacheKind, ScrapePart
from ...handlers.rescue_backoff import next_auto_retry_at  # (fork)
from ...observability import TaskLogPage, build_record_zip, network_hosts, read_task_log
from ...operator_context import UI, current_operator  # (fork)
from ...rescue_permanent import is_permanent_row  # (fork)
from ...scheduler import pause_state  # (fork)
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...task_warnings import from_result as warnings_from_result  # (fork)
from ...transient import RESULT_KEY as TRANSIENT_RESULT_KEY  # (fork)
from ...utils.model import to_resp
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..human_only import (  # (fork)
    GUARDED_TASK_TYPES,
    require_approval,
    require_nfo_approval,
    require_ui,
    syncs_nfo,
)
from ..models import (
    ActorScrapeSubmission,
    LegacyCleanupSubmission,  # (fork)
    RetranslateRequest,
    RetranslateResponse,
    ScrapeSubmission,
    TaskBatchSubmitRequest,
    TaskBatchSubmitResponse,
    TaskChildItem,
    TaskChildListResponse,
    TaskChildStatusCounts,
    TaskListItem,
    TaskListResponse,
    TaskResponse,
    TaskSubmission,
)
from ..models.tasks import (
    TaskBatchAction,
    TaskBatchRequest,
    TaskBatchResponse,
    TaskBatchScope,
    TaskCancelBy,  # (fork)
    TaskRescueFailure,  # (fork)
    TaskResumeRequest,
    TaskResumeResponse,
    TaskResumeStatus,
    TaskWorkerHoldRequest,
    TaskWorkerResponse,
    task_error_kind,  # (fork)
    task_retried_by,  # (fork)
)
from ..support.config_history import config_lock  # (fork)
from ..support.site_dedupe import recent_ok_indexes
from ..support.task_batch import execute_task_batch, task_batch_scope
from ..support.task_resolve import resolve_submission, submission_priority
from ..ui_session import (
    request_operator,  # (fork)
    ui_verdict,  # (fork)
)

logger = structlog.get_logger()

router = APIRouter(prefix="/tasks", tags=["tasks"])

# (fork) 标题取番号的任务类型: payload 带 `metadata_id` 的弃置任务.
_METADATA_TASK_TYPES = (TaskType.DISCARD, TaskType.DISCARD_RESTORE)

# 标题取库名的任务类型: payload 带 `library_id` 的库内任务.
_LIBRARY_TASK_TYPES = (  # (fork)
    TaskType.REFRESH,
    TaskType.ORGANIZE,
    TaskType.SCAN_INVALID,
    TaskType.DELETE,
    TaskType.LEGACY_CLEANUP,
)


async def _task_titles(repo: RepoDep, tasks: Sequence[Task]) -> dict[int, str | None]:
    """scrape→番号, actor_scrape→演员名, 库内任务→库名. 批量查库, 避免列表 N+1."""
    actor_ids = {
        int(p["actor_id"])
        for t in tasks
        if t.type == TaskType.ACTOR_SCRAPE and isinstance((p := t.payload or {}).get("actor_id"), int)
    }
    # (fork) 演员简介翻译: 只指定了一个演员时标题是演员名, 多个 / 全部演员不设标题.
    translate_actor_ids = {
        ids[0]
        for t in tasks
        if t.type == TaskType.ACTOR_OVERVIEW_TRANSLATE
        and isinstance(ids := (t.payload or {}).get("actor_ids"), list)
        and len(ids) == 1
        and isinstance(ids[0], int)
    }
    library_ids = {
        int(p["library_id"])
        for t in tasks
        if t.type in _LIBRARY_TASK_TYPES and isinstance((p := t.payload or {}).get("library_id"), int)
    }
    metadata_ids = {  # (fork)
        int(p["metadata_id"])
        for t in tasks
        if t.type in _METADATA_TASK_TYPES and isinstance((p := t.payload or {}).get("metadata_id"), int)
    }
    numbers = {m.id: m.number for m in await repo.get_metadata_by_ids(list(metadata_ids))}
    actor_names = await repo.get_actor_names(list(actor_ids | translate_actor_ids))
    library_names = await repo.get_library_names(list(library_ids))
    out: dict[int, str | None] = {}
    for t in tasks:
        if t.id is None:
            continue
        payload = t.payload or {}
        title: str | None = None
        if t.type == TaskType.SCRAPE:
            number = payload.get("number")
            title = str(number) if number else None
        elif t.type == TaskType.ACTOR_SCRAPE:
            actor_id = payload.get("actor_id")
            title = actor_names.get(int(actor_id)) if isinstance(actor_id, int) else None
        elif t.type == TaskType.ACTOR_OVERVIEW_TRANSLATE:  # (fork)
            ids = payload.get("actor_ids")
            if isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], int):
                title = actor_names.get(ids[0])
        elif t.type in _METADATA_TASK_TYPES:
            metadata_id = payload.get("metadata_id")
            title = numbers.get(int(metadata_id)) if isinstance(metadata_id, int) else None
        elif t.type in _LIBRARY_TASK_TYPES:
            library_id = payload.get("library_id")
            title = library_names.get(int(library_id)) if isinstance(library_id, int) else None
        out[t.id] = title
    return out


def _child_status(counts: dict[TaskStatus, int] | None, cancelled: int = 0) -> TaskChildStatusCounts:  # (fork)
    counts = counts or {}
    return TaskChildStatusCounts(
        queued=counts.get(TaskStatus.QUEUED, 0),
        running=counts.get(TaskStatus.RUNNING, 0),
        done=counts.get(TaskStatus.DONE, 0),
        failed=counts.get(TaskStatus.FAILED, 0) - cancelled,  # (fork)
        cancelled=cancelled,
    )


async def _decorate_tasks[T: TaskListItem](repo: RepoDep, tasks: Sequence[Task], model: type[T]) -> list[T]:
    """展示标题 + 直接后继计数. 一次批量, 避免列表 N+1.

    传 `TaskListItem` 得列表用的精简形状; 传 `TaskResponse` 时结果按判别联合校验.
    """
    titles = await _task_titles(repo, tasks)
    status_map = await repo.child_status_counts([t.id for t in tasks if t.id is not None])
    cancelled_map = await repo.cancelled_child_counts([t.id for t in tasks if t.id is not None])  # (fork)
    chain_map = await repo.chain_counts(  # (fork)
        [t.id for t in tasks if t.id is not None and t.status in (TaskStatus.DONE, TaskStatus.FAILED)]
    )
    failed_ids = await repo.translation_failed_task_ids([t.id for t in tasks if t.id is not None])
    rescue_failed_ids = await repo.rescue_failed_task_ids([t.id for t in tasks if t.id is not None])  # (fork)
    items: list[T] = []
    for t in tasks:
        child_status = _child_status(
            status_map.get(t.id) if t.id is not None else None, cancelled_map.get(t.id or 0, 0)
        )
        chain = chain_map.get(t.id or 0, ChainCounts())  # (fork)
        items.append(
            to_resp(model, t).model_copy(
                update={
                    "title": titles.get(t.id) if t.id is not None else None,
                    "child_count": sum(child_status.model_dump().values()),  # (fork) 含已取消
                    "child_status": child_status,
                    "pending_descendants": chain.pending,
                    "failed_descendants": chain.failed,
                    "translation_failed": t.id in failed_ids,
                    "rescue_failed": t.id in rescue_failed_ids,  # (fork)
                    "warning_count": sum(w.count for w in warnings_from_result(t.result)),  # (fork)
                    **_retry_fields(t),  # (fork)
                    "redo_available": t.status is TaskStatus.DONE and RESULT_REDO_KEY in (t.result or {}),  # (fork)
                    "retried_by": task_retried_by(t),  # (fork)
                    "error_kind": task_error_kind(t),  # (fork)
                    "translation_failed_descendants": chain.translation_failed,
                }
            )
        )
    return items


def _retry_fields(task: Task) -> dict[str, object]:
    """(fork) 排队中的自动再试: 第几次、最早什么时候开始."""
    state = (task.result or {}).get(TRANSIENT_RESULT_KEY) if task.status is TaskStatus.QUEUED else None
    if not isinstance(state, dict) or not state.get("count"):
        return {}
    return {
        "retry_attempt": int(state["count"]),
        "retry_at": datetime.fromtimestamp(float(state.get("not_before") or 0), UTC),
    }


async def _rescue_failures_of(repo: RepoDep, task: Task, config: ConfigManager | None) -> list[TaskRescueFailure]:
    """(fork) 任务详情的兜底来源失败行: 固定失败单标, 暂时失败带下次自动重试时间."""
    if task.id is None or task.type is not TaskType.SCRAPE:
        return []
    scraping = config.hot.scraping if config is not None else None
    out: list[TaskRescueFailure] = []
    for row in await repo.unresolved_rescue_failures_for_task(task.id):
        retry_at = (
            next_auto_retry_at(row, auto_retry=scraping.rescue_auto_retry, retry_max=scraping.rescue_retry_max)
            if scraping is not None
            else None
        )
        out.append(
            TaskRescueFailure(
                site=row.site,
                reason=row.reason,
                permanent=is_permanent_row(row.status),
                retries=row.retries,
                next_retry_at=retry_at,
            )
        )
    return out


async def _to_resp(repo: RepoDep, task: Task, config: ConfigManager | None = None) -> TaskResponse:
    """详情: 结果按判别联合校验, 并核对成员类型与任务类型; 读不出来或不一致时置空."""
    resp = (await _decorate_tasks(repo, [task], TaskResponse))[0]
    resp = resp.model_copy(
        update={  # (fork)
            "rescue_failures": await _rescue_failures_of(repo, task, config),
            "warnings": warnings_from_result(task.result),
            "error_detail": (task.result or {}).get(ERROR_DETAIL_KEY),
            "llm_fallbacks": (task.result or {}).get("llm_fallbacks", ""),  # (fork)
        }
    )
    if task.result is None:
        return resp
    # 缺 type 的行属预期状态 (每次展开都会命中), 降到 debug; 真的写坏了要靠记录目录排查.
    if resp.result is None:
        logger.debug("task result unreadable", task_id=task.id, task_type=str(task.type))
        return resp
    if resp.result.type != task.type:
        logger.debug(
            "task result type mismatch",
            task_id=task.id,
            task_type=str(task.type),
            result_type=str(resp.result.type),
        )
        return resp.model_copy(update={"result": None})
    return resp


@router.get("")
async def list_tasks(
    repo: RepoDep,
    status: Annotated[list[TaskStatus] | None, Query(description="Filter by task status (multiple)")] = None,
    type: Annotated[list[TaskType] | None, Query(description="Filter by task type (multiple)")] = None,
    root_task_id: Annotated[
        int | None, Query(description="Filter to a task chain (all tasks sharing the root)")
    ] = None,
    translation_failed: Annotated[
        bool, Query(description="Only chains containing a scrape whose translation failed (film kept original text)")
    ] = False,
    rescue_failed: Annotated[
        bool, Query(description="(fork) Only chains containing a task with an unresolved fallback-site failure")
    ] = False,
    has_warnings: Annotated[bool, Query(description="(fork) Only chains containing a task with step problems")] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort_by: Annotated[TaskSortField, Query(description="Sort field")] = TaskSortField.CREATED_AT,
    order: Annotated[SortOrder, Query(description="Sort order")] = SortOrder.DESC,
) -> TaskListResponse:
    """默认只返回链根 (roots_only). 子任务由 /children 按需加载;
    显式 root_task_id 时返回该链全部任务."""
    items = (
        await repo.list_tasks_by_root(root_task_id)
        if root_task_id is not None
        else await repo.list_tasks(
            statuses=status,
            task_types=type,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            order=order,
            roots_only=True,
            translation_failed=translation_failed,
            rescue_failed=rescue_failed,  # (fork)
            has_warnings=has_warnings,  # (fork)
        )
    )
    total = (
        len(items)
        if root_task_id is not None
        else await repo.count_tasks(
            statuses=status,
            task_types=type,
            roots_only=True,
            translation_failed=translation_failed,
            rescue_failed=rescue_failed,  # (fork)
            has_warnings=has_warnings,  # (fork)
        )
    )
    return TaskListResponse(items=await _decorate_tasks(repo, items, TaskListItem), total=total)


@router.get("/{task_id}/children")
async def get_task_children(
    task_id: int,
    repo: RepoDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskChildListResponse:
    """直接后继 (TaskLink 出边). total 为出边总数, 不受本页截断."""
    if await repo.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    pairs = await repo.list_children(task_id, limit=limit, offset=offset)
    decorated = await _decorate_tasks(repo, [task for task, _ in pairs], TaskListItem)
    parent_counts = await repo.child_status_counts([task_id])
    total = sum(parent_counts.get(task_id, {}).values())
    return TaskChildListResponse(
        items=[
            TaskChildItem.model_validate({**resp.model_dump(), "link_key": key})
            for resp, (_, key) in zip(decorated, pairs, strict=True)
        ],
        total=total,
    )


@router.post("", status_code=202)
async def submit_task(
    request: Request, req: Annotated[TaskSubmission, Body(...)], repo: RepoDep, config: ConfigDep
) -> TaskResponse:
    if req.type in GUARDED_TASK_TYPES:  # (fork) 挪动或删除片库文件的任务只认本人
        require_approval(request, organize=req.type == TaskType.ORGANIZE)
    if isinstance(req, LegacyCleanupSubmission) and not config.hot.legacy_cleanup.enabled:
        raise HTTPException(status_code=409, detail=DISABLED_MESSAGE)
    task_type, payload = await resolve_submission(req, repo)
    require_nfo_approval(request, config.hot.facet_dedup.sync_nfo, task_type, payload)  # (fork)
    if isinstance(payload, ScrapePayload) and not await _partial_scrape_has_entry(repo, payload, {}):
        _log_partial_skipped("tasks_submit", [payload.number])
        raise HTTPException(status_code=404, detail=f"番号 {payload.number} 还没刮过, 不能只重做一部分, 请整部刮削")
    if task_type is TaskType.SCRAPE:
        # 同一文件已有排队中的刮削任务时覆盖其载荷而不新建. 单部手动刮削归「零散任务」组.
        [(task, overwritten)] = await repo.submit_scrape_tasks([payload])
        if overwritten:
            logger.info("queued scrape task overwritten", task_id=task.id)
    elif isinstance(payload, RefreshPayload):
        # 扫描: 一次请求一组, 派生的刮削 / 整理都归这组.
        library_names = await repo.get_library_names([payload.library_id])
        group = await repo.create_task_group(
            TaskGroupKind.SCAN,
            library_names.get(payload.library_id, ""),
            {"library_id": payload.library_id, "path": payload.path},
        )
        task = await repo.create_task(task_type=task_type, payload=payload, group_id=group.id)
    elif task_type is TaskType.ACTOR_SCRAPE:
        # 单个演员: 归「零散任务」组 (整批演员请求另走批量提交).
        task = await repo.create_task(
            task_type=task_type, payload=payload, priority=interactive_priority(config.hot, task_type)
        )  # (fork) 交互任务提档
    else:
        # 其余提交 (重刮、库级整理、系列刷新、演员推送、R18 导入、清理、删除、无效文件扫描等) 一次请求一组.
        library_id = getattr(payload, "library_id", None)
        library_names = await repo.get_library_names([library_id]) if isinstance(library_id, int) else {}
        group = await repo.create_task_group(
            TaskGroupKind.SUBMIT,
            library_names.get(library_id, "") if isinstance(library_id, int) else "",
            {"task_type": task_type.value, **({"library_id": library_id} if isinstance(library_id, int) else {})},
        )
        task = await repo.create_task(
            task_type=task_type,
            payload=payload,
            group_id=group.id,
            priority=max(submission_priority(task_type), interactive_priority(config.hot, task_type)),
        )  # (fork) 管理类任务高一级 (Q224) 与交互任务提档取较大值
    # mode="json": 该日志经 WS 广播时会被 json 序列化, payload 中的 set/enum 等需转为原生类型.
    logger.info("task submitted", task_id=task.id, task_type=task_type, payload=payload.model_dump(mode="json"))
    return await _to_resp(repo, task)


@router.post("/retranslate")
async def retranslate_untranslated(req: Annotated[RetranslateRequest, Body(...)], repo: RepoDep) -> RetranslateResponse:
    """简介该译而没译成 (留着日文或英文原文、或是拒答) 的影片只重译 (``parts=[translation]``): 复用各站快照, 不请求来源站, 只对没缓存的重新翻译.

    失败的译文不进缓存, 所以会重译. 该文件已有排队刮削时沿用其 ``legacy_nfo``, 没有则不读旧 NFO (只重译, 用不着).
    """
    files = await repo.list_untranslated_plot_files(library_id=req.library_id, metadata_ids=req.metadata_ids)  # (fork)
    numbers = list(dict.fromkeys(f.number for f in files))
    if req.dry_run or not files:
        return RetranslateResponse(matched=len(files), numbers=numbers)
    group = await repo.create_task_group(
        TaskGroupKind.RETRANSLATE,
        "",
        {"library_id": req.library_id, "matched": len(files), "scoped_ids": req.metadata_ids is not None},  # (fork)
    )
    queued_legacy = await repo.queued_scrape_legacy_nfo([f.media_id for f in files])
    payloads = [
        ScrapePayload(
            number=f.number,
            content_type=f.content_type,
            media_file_id=f.media_id,
            use_cache={CacheKind.metadata, CacheKind.trans},
            legacy_nfo=queued_legacy.get(f.media_id, False),
            no_organize=True,
            parts={ScrapePart.translation},  # (fork) 只重译: 复用各站快照, 不为它请求来源站、不重做图片
        )
        for f in files
    ]
    created = await repo.submit_scrape_tasks(payloads, group_id=group.id)
    task_ids = [task.id for task, _ in created if task.id is not None]
    overwritten = sum(1 for _, was in created if was)
    logger.info("retranslate submitted", matched=len(files), submitted=len(task_ids), overwritten=overwritten)
    return RetranslateResponse(
        matched=len(files), numbers=numbers, submitted=len(task_ids), overwritten=overwritten, task_ids=task_ids
    )


@router.get("/schema")
async def get_task_schema() -> dict:
    return TypeAdapter(TaskSubmission).json_schema()


@router.get("/worker")
async def get_task_worker(runtime: RuntimeDep, config: ConfigDep) -> TaskWorkerResponse:
    return _worker_state(runtime, config)


def _worker_state(runtime: RuntimeDep, config: ConfigDep) -> TaskWorkerResponse:
    state = pause_state.load(config.cold.data_dir) if runtime.worker.is_paused else None  # (fork)
    return TaskWorkerResponse(
        paused=runtime.worker.is_paused,
        held_types=list(config.hot.worker.held_types),
        paused_by=state.by if state else None,
        paused_at=state.at if state else None,
    )


async def _set_held_types(config: ConfigDep, types: list[TaskType], *, hold: bool) -> None:
    async with config_lock(config):  # (fork) 和保存 / 改回设置排队
        current = list(config.hot.worker.held_types)
        wanted = set(types)
        held = list(dict.fromkeys([*current, *types])) if hold else [t for t in current if t not in wanted]
        if held != current:
            config.update({"worker": {"held_types": [str(t) for t in held]}})


@router.post("/worker/hold")
async def hold_task_types(
    req: Annotated[TaskWorkerHoldRequest, Body(...)], runtime: RuntimeDep, config: ConfigDep
) -> TaskWorkerResponse:
    """挡住这些类型 (不再认领, 已在跑的不受影响); 落盘到配置, 与 PATCH /config 一致.

    (fork) 只给程序 / 脚本用 (界面用设置与任务页的放行), 界面没有入口; 脚本调用要带名字和用户同意的原话.
    """
    await _set_held_types(config, req.types, hold=True)
    return _worker_state(runtime, config)


@router.post("/worker/release")
async def release_task_types(
    request: Request, req: Annotated[TaskWorkerHoldRequest, Body(...)], runtime: RuntimeDep, config: ConfigDep
) -> TaskWorkerResponse:
    """放行这些类型. 放行整理只认界面 (Q501): 整理只由用户本人发起."""
    if TaskType.ORGANIZE in req.types:
        require_ui(request)
    releases = TaskType.ORGANIZE in req.types and TaskType.ORGANIZE in config.hot.worker.held_types
    await _set_held_types(config, req.types, hold=False)
    if releases:
        await runtime.ui_sessions.note_organize_released(ui_verdict(request).session_id)
    return _worker_state(runtime, config)


@router.post("/worker/pause")
async def pause_task_worker(
    runtime: RuntimeDep,
    config: ConfigDep,
    by: Annotated[
        TaskCancelBy | None, Query(description="(fork) 谁暂停的; 不给时界面记 user, 脚本与线程记 system")
    ] = None,
) -> TaskWorkerResponse:
    if by is None:  # (fork) 按请求来源认
        by = TaskCancelBy.USER if current_operator() in (None, UI) else TaskCancelBy.SYSTEM
    pause_state.save(config.cold.data_dir, str(by))  # (fork) 重启后仍是暂停
    runtime.worker.set_paused(True)
    return _worker_state(runtime, config)


@router.post("/worker/resume")
async def resume_task_worker(runtime: RuntimeDep, config: ConfigDep) -> TaskWorkerResponse:
    # 启动时等待决定的暂停: 直接恢复等同选「继续」, 待决定状态一并清掉.
    async with runtime.resume_lock:
        runtime.resume_pending = False
        pause_state.clear(config.cold.data_dir)  # (fork)
        runtime.worker.set_paused(False)
    return _worker_state(runtime, config)


@router.get("/resume")
async def get_task_resume(runtime: RuntimeDep, repo: RepoDep, config: ConfigDep) -> TaskResumeStatus:
    """启动时上次没做完的任务数 (只数启动快照内的). 无副作用: worker 只在决定 / 恢复时才恢复."""
    if not runtime.resume_pending:
        return TaskResumeStatus(pending=False)
    summary = await summarize_unfinished(repo, runtime.resume_scope, config.hot.worker.held_types)
    return TaskResumeStatus(pending=True, **summary.model_dump())


@router.post("/resume")
async def decide_task_resume(
    request: Request,
    req: Annotated[TaskResumeRequest, Body(...)],
    runtime: RuntimeDep,
    repo: RepoDep,
    config: ConfigDep,
) -> TaskResumeResponse:
    """对启动时没做完的任务作决定; 没有待决定的事时 409. 处置完才恢复 worker; 并发的决定只有第一个执行."""
    async with runtime.resume_lock:
        if not runtime.resume_pending:
            raise HTTPException(status_code=409, detail="没有待决定的恢复")
        # (fork) 重新提交会把没做完的整理任务再排一遍
        unfinished = (TaskStatus.QUEUED, TaskStatus.RUNNING)
        if req.action == "restart" and await repo.list_tasks(
            statuses=unfinished, task_types=(TaskType.ORGANIZE,), limit=1
        ):
            require_approval(request, organize=True)
        if req.action == "restart":
            outcome = await restart_unfinished(repo, runtime.resume_scope)
        elif req.action == "discard":
            outcome = await discard_all(repo, runtime.resume_scope)
        else:
            outcome = ResumeOutcome(action="continue")
        runtime.resume_pending = False
        runtime.worker.set_paused(pause_state.load(config.cold.data_dir) is not None)  # (fork) 之前按下的暂停照旧
    return TaskResumeResponse.model_validate(outcome.model_dump())


@router.get("/batch/scope")
async def batch_task_scope(
    repo: RepoDep,
    action: TaskBatchAction,
    status: Annotated[list[TaskStatus] | None, Query()] = None,
    type: Annotated[list[TaskType] | None, Query()] = None,
) -> TaskBatchScope:
    """(fork) 按筛选批量操作现在会涉及的任务; 提交时作 ``seen_ids`` 带回."""
    return TaskBatchScope(ids=await task_batch_scope(repo, action, status, type))


@router.post("/batch")
async def batch_tasks(
    request: Request,  # (fork)
    req: Annotated[TaskBatchRequest, Body(...)],
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
) -> TaskBatchResponse:
    """``task_ids`` 与 status/type 互斥."""

    # (fork) 重试受限类型的任务就是再排一次; 界面请求本来放行, 不必查
    def check_retry(tasks: Sequence[Task]) -> None:
        # (fork, Q614) 查的就是要重排的那一批 (已取消的也在内), 不另按状态查一遍
        enabled = config.hot.facet_dedup.sync_nfo
        if any(t.type in GUARDED_TASK_TYPES or (enabled and syncs_nfo(t.type, t.payload)) for t in tasks):
            require_approval(request, organize=any(t.type == TaskType.ORGANIZE for t in tasks))

    checked = req.action == TaskBatchAction.RETRY and request_operator(request) != UI
    authorize = check_retry if checked else None
    if req.task_ids is None and req.group_id is None and req.seen_ids is None:
        if authorize is not None:  # (fork) 受限类型没带原话的仍回 403
            authorize(await repo.find_tasks(task_ids=await task_batch_scope(repo, req.action, req.status, req.type)))
        raise HTTPException(status_code=422, detail="按筛选批量要带上看到的任务 (seen_ids)")
    by = req.by or (TaskCancelBy.USER if request_operator(request) == UI else TaskCancelBy.SYSTEM)  # (fork)
    result = await execute_task_batch(
        action=req.action,
        repo=repo,
        cancel_task=runtime.cancel_task,
        log_dir=config.cold.log_dir,
        task_ids=req.task_ids,
        statuses=req.status,
        task_types=req.type,
        cancel_error=system_cancel_error(req.reason) if by == TaskCancelBy.SYSTEM else TASK_CANCEL_ERROR,  # (fork)
        group_id=req.group_id,  # (fork)
        include_descendants=req.include_descendants,  # (fork)
        seen_ids=req.seen_ids,  # (fork)
        authorize=authorize,  # (fork, Q614)
    )
    logger.info(
        "tasks batch",
        action=req.action,
        group_id=req.group_id,  # (fork)
        affected=result.affected,
        skipped=result.skipped,
        missing=result.missing,
        submitted=result.submitted,
    )
    return result


async def _partial_scrape_has_entry(repo: Repository, payload: ScrapePayload, known: dict[str, bool]) -> bool:
    """(fork) 只重做一部分 (``parts`` 非空) 的刮削要复用库里的快照, 同号条目 (任一 variant) 不存在就无从做起.

    整部刮削不受影响 (恒为真). ``known`` 是同一批内按番号 (大小写不敏感) 的查询缓存.
    """
    if not payload.parts:
        return True
    key = payload.number.casefold()
    if key not in known:
        known[key] = bool(await repo.list_metadata_by_number(payload.number))
    return known[key]


def _log_partial_skipped(source: str, numbers: list[str]) -> None:
    """(fork) 只重做部分的刮削因番号不在库被拒: 记一条 INFO (数量 + 最多 5 个番号样本 + 提交来源), 事后能查是谁交的."""
    logger.info("partial scrape skipped: no entry", source=source, count=len(numbers), samples=numbers[:5])


async def _resolve_batch_submission(
    submission: TaskSubmission,
    repo: Repository,
    files_by_id: dict[int, MediaFile],
    known_actors: set[int],
    known_numbers: dict[str, bool],  # (fork)
    partial_skipped: list[str],
) -> tuple[TaskType, BaseModel] | None:
    """解析单条提交; 目标实体不存在返回 None (计入 missing), 参数级错误照常抛出."""
    if isinstance(submission, LegacyCleanupSubmission):  # (fork)
        raise HTTPException(status_code=422, detail="清除旧文件需要先预览再确认, 不支持批量提交")
    if isinstance(submission, ScrapeSubmission):
        media = files_by_id.get(submission.media_id) if submission.media_id is not None else None
        payload = submission.build_payload(media)
        if payload is None:  # (fork)
            return None
        if not await _partial_scrape_has_entry(repo, payload, known_numbers):
            partial_skipped.append(payload.number)
            return None
        return TaskType.SCRAPE, payload
    if isinstance(submission, ActorScrapeSubmission):
        if submission.actor_id not in known_actors:
            return None
        return TaskType.ACTOR_SCRAPE, ActorScrapePayload(
            actor_id=submission.actor_id,
            use_cache=submission.use_cache,
            ask_javdb=submission.ask_javdb,
            sync_nfo=True,
            recheck_misses=True,  # (fork) 用户手动提交: 不沿用「查无」记忆
        )  # (fork) javdb 按需: 只有单个演员页的提交带 ask_javdb
    return await resolve_submission(submission, repo)


def _batch_dedupe_key(entry: tuple[TaskType, BaseModel]) -> tuple[TaskType, str, int | None] | None:
    """同请求内语义重复的判别键; 其余类型各自独立, 不去重 (键为 None)."""
    task_type, payload = entry
    if task_type is TaskType.SCRAPE:
        assert isinstance(payload, ScrapePayload)
        # 同番号不同文件保留: 每个文件各有一次落库与自动整理
        return TaskType.SCRAPE, payload.number.casefold(), payload.media_file_id
    if task_type is TaskType.ACTOR_SCRAPE:
        assert isinstance(payload, ActorScrapePayload)
        return TaskType.ACTOR_SCRAPE, "", payload.actor_id
    return None


@router.post("/batch/submit", status_code=202)
async def batch_submit_tasks(  # (fork)
    request: Request, req: TaskBatchSubmitRequest, repo: RepoDep, config: ConfigDep
) -> TaskBatchSubmitResponse:
    """批量提交任务. 逐项解析同单条提交, 同类型合并为一次入队事务.

    ``missing`` 只覆盖目标实体不存在 (404); 只重做一部分 (``parts`` 非空) 的刮削要求同号条目已存在, 否则同样算 missing、不建任务 (整部刮削不受影响); 路径越界 / 参数互斥等仍是整批中断.
    只补某一站 (``only_sites`` 单个站且点名重取) 的刮削, 该站该号最近 24 小时已成功取到的丢弃, 计入 ``skipped``.
    同一文件已有排队中的刮削任务时不再新建: 新提交的参数覆盖旧任务的载荷, 该任务 id 照常出现在 ``task_ids``, 并计入 ``overwritten``.
    """
    submissions = req.submissions
    if any(s.type in GUARDED_TASK_TYPES for s in submissions):  # (fork) 同单条提交
        require_approval(request, organize=any(s.type == TaskType.ORGANIZE for s in submissions))
    media_ids = {s.media_id for s in submissions if isinstance(s, ScrapeSubmission) and s.media_id is not None}
    files_by_id = (
        {f.id: f for f in await repo.list_media_files(limit=None, ids=sorted(media_ids)) if f.id is not None}
        if media_ids
        else {}
    )
    actor_ids = {s.actor_id for s in submissions if isinstance(s, ActorScrapeSubmission)}
    # 存在性检查借 get_actor_names: 不存在的 id 不出现在结果里.
    known_actors = set(await repo.get_actor_names(sorted(actor_ids))) if actor_ids else set()

    entries: list[tuple[TaskType, BaseModel] | None] = []
    seen: set[tuple[TaskType, str, int | None]] = set()
    missing = 0
    skipped = 0
    known_numbers: dict[str, bool] = {}  # (fork)
    partial_skipped: list[str] = []
    for submission in submissions:
        try:
            entry = await _resolve_batch_submission(  # (fork)
                submission, repo, files_by_id, known_actors, known_numbers, partial_skipped
            )
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            entry = None
        if entry is None:
            missing += 1
            entries.append(None)
            continue
        key = _batch_dedupe_key(entry)
        if key is not None:
            if key in seen:
                skipped += 1
                entries.append(None)
                continue
            seen.add(key)
        entries.append(entry)

    if partial_skipped:
        _log_partial_skipped("tasks_batch_submit", partial_skipped)

    # (fork) 只补某一站的刮削: 该站该号最近已成功取到的不再重复提交 (计入 skipped).
    scrape_positions = [
        i for i, entry in enumerate(entries) if entry is not None and isinstance(entry[1], ScrapePayload)
    ]
    scrape_payloads: list[ScrapePayload] = []
    for i in scrape_positions:
        entry = entries[i]
        if entry is not None and isinstance(entry[1], ScrapePayload):
            scrape_payloads.append(entry[1])
    for offset in sorted(await recent_ok_indexes(repo, scrape_payloads)):
        entries[scrape_positions[offset]] = None
        skipped += 1

    for entry in entries:  # (fork)
        if entry is not None:
            require_nfo_approval(request, config.hot.facet_dedup.sync_nfo, *entry)
    grouped: dict[TaskType, list[BaseModel]] = {}
    for entry in entries:
        if entry is not None:
            grouped.setdefault(entry[0], []).append(entry[1])

    # 一次批量提交一组 (无可入队项时不建空组).
    group_id: int | None = None
    if grouped:
        group = await repo.create_task_group(
            TaskGroupKind.BATCH_SUBMIT, "", {"source": "tasks_batch_submit", "submissions": len(submissions)}
        )
        group_id = group.id

    # 刮削: 同一文件已有排队中的任务时覆盖其载荷 (task_ids 里放被覆盖的那条), 其余类型照常入队.
    created: dict[TaskType, Iterator[tuple[Task, bool]]] = {}
    for task_type, payloads in grouped.items():
        if task_type is TaskType.SCRAPE:
            created[task_type] = iter(await repo.submit_scrape_tasks(payloads, group_id=group_id))
        else:
            created[task_type] = iter(
                (task, False)
                for task in await repo.create_tasks(
                    task_type,
                    payloads,
                    group_id=group_id,
                    priority=max(  # (fork) 同单个提交: 管理类高一级与交互任务提档取较大值
                        submission_priority(task_type), interactive_priority(config.hot, task_type, len(payloads))
                    ),
                )
            )
    task_ids: list[int] = []
    overwritten = 0  # (fork)
    for entry in entries:
        if entry is None:
            continue
        task, was_overwritten = next(created[entry[0]])  # (fork)
        overwritten += was_overwritten
        if task.id is not None:
            task_ids.append(task.id)

    logger.info(  # (fork)
        "tasks batch submitted", submitted=len(task_ids), overwritten=overwritten, missing=missing, skipped=skipped
    )
    return TaskBatchSubmitResponse(
        submitted=len(task_ids), overwritten=overwritten, missing=missing, skipped=skipped, task_ids=task_ids
    )


@router.get("/{task_id}")
async def get_task(task_id: int, repo: RepoDep, config: ConfigDep) -> TaskResponse:  # (fork)
    task = await repo.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return await _to_resp(repo, task, config)


@router.post("/{task_id}/redo-failed", status_code=202)
async def redo_failed_items(request: Request, task_id: int, repo: RepoDep, config: ConfigDep) -> TaskResponse:
    """(fork) 「完成但有问题」的任务: 只把没做成的那部分重新做一遍."""
    task = await repo.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    payload = (task.result or {}).get(RESULT_REDO_KEY)
    if task.status is not TaskStatus.DONE or not isinstance(payload, dict) or task_retried_by(task) is not None:
        raise HTTPException(status_code=409, detail="这个任务没有可重做的失败项, 或已经重做过")
    if task.type in GUARDED_TASK_TYPES:  # (fork)
        require_approval(request, organize=task.type == TaskType.ORGANIZE)
    # 重做不带整理 (第一次跑时该整理的已经排过); 是用户按的, 不留记号、不告警.
    payload = without_organize(task.type, payload, mark=False) or payload
    require_nfo_approval(request, config.hot.facet_dedup.sync_nfo, task.type, payload)  # (fork)
    if task.type is TaskType.SCRAPE and ScrapePart.images in (payload.get("parts") or ()):
        payload = {**payload, "refetch_images": True}  # 只重做图片: 没下到的现在就取
    created = await repo.retry_tasks([task], payloads={task.id: payload})
    return await _to_resp(repo, created[0], config)


@router.get("/{task_id}/log")
async def get_task_log(
    task_id: int,
    repo: RepoDep,
    config: ConfigDep,
    limit: Annotated[int, Query(ge=1, le=5000, description="Max entries from the end of task.log")] = 5000,
) -> TaskLogPage:
    """任务日志尾部. 记录文件不存在时返回空页."""
    if await repo.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return read_task_log(config.cold.log_dir, task_id, limit=limit)


@router.get("/{task_id}/record")
async def get_task_record(
    task_id: int,
    repo: RepoDep,
    config: ConfigDep,
):
    """导出任务记录 (zip). 永远是脱敏记录: 任务目录不保存密钥原值 (Q116), 没有带密钥导出."""  # (fork)
    task = await repo.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status not in (TaskStatus.DONE, TaskStatus.FAILED):
        raise HTTPException(status_code=409, detail="只有已结束的任务才能导出任务记录")

    try:
        # (fork) 媒体库在网络共享上的主机名也要遮; 打包不占事件循环
        libraries = await repo.list_libraries()
        hosts = network_hosts(path for lib in libraries for path in (lib.path, *lib.extra_paths, lib.cloud_path or ""))
        data = await asyncio.to_thread(build_record_zip, config.cold.log_dir, task_id, hosts=hosts)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="该任务没有任务记录") from None

    return StreamingResponse(
        iter([data]),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="task-{task_id}-record.zip"'},
    )
