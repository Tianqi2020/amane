"""成果清单 (第三层): 列表、汇总、发起核对. 口径见 ``library/outputs.py`` 与 ``library/outputs_check.py``."""

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import SortOrder, TaskStatus, TaskType
from ...db.review_sort import OutputSortField
from ...handlers import OutputsCheckPayload, OutputsCheckResult
from ...library.outputs import OutputQuery, get_outputs, output_key
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...sources.safeopen import DatabaseUnavailable
from ..deps import ConfigDep, RepoDep
from ..models.outputs import (
    OutputItem,
    OutputsCheckRequest,
    OutputsCheckResponse,
    OutputsLastCheck,
    OutputsLibraryCount,
    OutputsListResponse,
    OutputsSummaryResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/outputs", tags=["outputs"])

_CHECK_STATUSES = frozenset({"ok", "missing", "modified", "replaced", "unreadable", "problem", "unchecked"})


def _unavailable(exc: DatabaseUnavailable) -> HTTPException:
    logger.warning("outputs db unavailable", reason=str(exc))
    return HTTPException(status_code=503, detail=str(exc))


def _item(row: dict) -> OutputItem:
    return OutputItem.model_validate({**row, "test_mode": bool(row["test_mode"])})


@router.get("")
async def list_outputs(
    repo: RepoDep,
    metadata_id: int | None = None,
    media_file_id: int | None = None,
    library_id: int | None = None,
    kind: str | None = None,
    check_status: Annotated[
        str | None,
        Query(description="ok / missing / modified / replaced / unreadable / problem (核对过且不一致) / unchecked"),
    ] = None,
    include_history: Annotated[bool, Query(description="含被取代的历史行 (默认只列每个路径的当前行)")] = False,
    present_only: Annotated[
        bool, Query(description="只列清单认为路径上现在应有东西的当前行 (create / replace / move_in)")
    ] = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    sort: OutputSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> OutputsListResponse:
    """列清单行 (按 id 从新到旧). 行里不含原文, ``has_content`` 标明有没有存."""
    if check_status is not None and check_status not in _CHECK_STATUSES:
        raise HTTPException(status_code=422, detail=f"check_status 取值不对: {check_status}")
    store = get_outputs()
    query = OutputQuery(
        metadata_id=metadata_id,
        media_file_id=media_file_id,
        library_id=library_id,
        kind=kind,
        check_status=check_status,
        include_history=include_history,
        present_only=present_only,
    )
    if library_id is not None:
        library = await repo.get_library(library_id)
        query.library_root_key = output_key(library.path) if library is not None else None
    try:
        rows, total = await asyncio.to_thread(
            store.list_rows, query, offset=offset, limit=limit, sort=sort, order=order
        )
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc
    return OutputsListResponse(items=[_item(r) for r in rows], total=total, offset=offset, limit=limit)


@router.get("/summary")
async def outputs_summary(repo: RepoDep) -> OutputsSummaryResponse:
    """总条数、没记进清单的次数、核对状态计数、最近一次核对结果."""
    store = get_outputs()
    try:
        data = await asyncio.to_thread(store.summary)
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc
    last_check: OutputsLastCheck | None = None
    tasks = await repo.list_tasks(statuses=[TaskStatus.DONE], task_types=[TaskType.OUTPUTS_CHECK], limit=50)
    if tasks and tasks[0].result is not None and tasks[0].id is not None:
        last_check = OutputsLastCheck(
            task_id=tasks[0].id,
            finished_at=tasks[0].finished_at.isoformat() if tasks[0].finished_at else None,
            result=OutputsCheckResult.model_validate(tasks[0].result),
        )
    # 「上次核对以来」的基线只认全库核对: 只核对一部片 / 一个库 / 一种成果的核对没看过别处, 不能让别处的未记次数清零.
    baseline = next(
        (
            int(task.result.get("unrecorded", 0))
            for task in tasks
            if task.result is not None
            and not any(task.payload.get(scope) is not None for scope in ("library_id", "metadata_id", "kind"))
        ),
        None,
    )
    return OutputsSummaryResponse(
        enabled=data["enabled"],
        current=data["current"],
        total=data["total"],
        present=data["present"],
        by_action=data["by_action"],
        by_kind=data["by_kind"],
        by_library=[OutputsLibraryCount(**item) for item in data["by_library"]],
        last_at=data["last_at"],
        unrecorded=store.unrecorded,
        unrecorded_since_check=max(0, store.unrecorded - baseline) if baseline is not None else store.unrecorded,
        check_counts=data["check_counts"],
        last_check=last_check,
    )


@router.post("/check", status_code=202)
async def check_outputs(body: OutputsCheckRequest, repo: RepoDep, config: ConfigDep) -> OutputsCheckResponse:
    """提交 ``OUTPUTS_CHECK``: 只读核对清单里的当前行与磁盘现状 (丢了 / 被改了 / 被换了), 不改 NAS、不修复, 读 NAS 限速.

    已有同类任务在排队或运行时 409.
    """
    if not get_outputs().enabled:
        raise HTTPException(status_code=503, detail="outputs manifest unavailable")
    task = await repo.create_task_if_none_active(
        TaskType.OUTPUTS_CHECK,
        OutputsCheckPayload(**body.model_dump()),
        priority=interactive_priority(config.hot, TaskType.OUTPUTS_CHECK),  # (fork) 交互任务提档
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有成果清单核对任务在排队或运行")
    assert task.id is not None
    logger.info("outputs check submitted", task_id=task.id)
    return OutputsCheckResponse(task_id=task.id)
