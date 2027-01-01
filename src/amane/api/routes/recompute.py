"""离线重算 (``RECOMPUTE``): 发起、运行列表、逐片结果与差异、采用. 口径见 ``handlers/recompute.py`` 与 ``lineage/recompute.py``.

采用只排普通刮削 (``offline=True``: 来源库快照、不请求、不调模型; ``no_organize=True``: 不整理), 整理只由用户本人发起.
"""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import SortOrder, TaskGroupKind, TaskType
from ...db.review_sort import RecomputeResultSortField
from ...handlers import RecomputePayload, ScrapePayload
from ...handlers.rule_rerun import adopt_payload  # (fork) 与自动重跑的采用同一份载荷
from ...lineage import recompute as store_api
from ...lineage.store import LineageStore
from ...reviews.rejudge.service import rescrape_payload_for
from ...scheduler.interactive import interactive_priority
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.recompute import (
    RecomputeAdoptRequest,
    RecomputeAdoptResponse,
    RecomputeRescrapeRequest,
    RecomputeRescrapeResponse,
    RecomputeResultDetail,
    RecomputeResultItem,
    RecomputeResultsResponse,
    RecomputeRunItem,
    RecomputeRunsResponse,
    RecomputeStartRequest,
    RecomputeStartResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/recompute", tags=["recompute"])


def _store(runtime: RuntimeDep) -> LineageStore:
    store = runtime.lineage_store
    if store is None:
        raise HTTPException(status_code=503, detail="lineage store unavailable")
    return store


@router.post("", status_code=202)
async def recompute_start(
    body: RecomputeStartRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> RecomputeStartResponse:
    """提交 ``RECOMPUTE``: 只算不写主库; 已有离线重算在排队或运行时 409."""
    _store(runtime)
    # 一次离线重算一组 (不混进当天的零散任务); 已有重算在跑 (409) 时顺手删掉刚建的空组.
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {"source": "recompute", "scope": body.scope})
    task = await repo.create_task_if_none_active(
        TaskType.RECOMPUTE,
        RecomputePayload(**body.model_dump()),
        priority=interactive_priority(config.hot, TaskType.RECOMPUTE),
        group_id=group.id,
    )
    if task is None:
        if group.id is not None:
            await repo.delete_task_group_if_empty(group.id)
        raise HTTPException(status_code=409, detail="已有离线重算任务在排队或运行")
    assert task.id is not None
    logger.info("recompute submitted", task_id=task.id, scope=body.scope)
    return RecomputeStartResponse(task_id=task.id)


@router.get("/runs")
async def recompute_list_runs(
    runtime: RuntimeDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> RecomputeRunsResponse:
    rows = await store_api.list_runs(_store(runtime), limit)
    return RecomputeRunsResponse(items=[RecomputeRunItem.model_validate(row) for row in rows])


@router.get("/runs/{run_id}/results")
async def recompute_list_results(
    run_id: str,
    runtime: RuntimeDep,
    status: Annotated[str | None, Query(pattern="^(same|differs|needs_model|failed|no_online_source)$")] = None,
    field: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: RecomputeResultSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> RecomputeResultsResponse:
    store = _store(runtime)
    if await store_api.get_run(store, run_id) is None:
        raise HTTPException(status_code=404, detail="没有这次运行")
    rows, total = await store_api.list_results(
        store,
        run_id,
        status=status,
        field_name=field,
        offset=(page - 1) * page_size,
        limit=page_size,
        sort=sort,
        order=order,
    )
    return RecomputeResultsResponse(items=[RecomputeResultItem.model_validate(r) for r in rows], total=total)


@router.get("/results/{metadata_id}")
async def recompute_get_result(metadata_id: int, runtime: RuntimeDep) -> RecomputeResultDetail:
    row = await store_api.get_result(_store(runtime), metadata_id)
    if row is None:
        raise HTTPException(status_code=404, detail="这部片没有重算结果")
    return RecomputeResultDetail.model_validate(row)


@router.post("/adopt", status_code=202)
async def recompute_adopt(body: RecomputeAdoptRequest, repo: RepoDep, runtime: RuntimeDep) -> RecomputeAdoptResponse:
    """采用重算结果: 对「当前结果为有差异」的片排离线刮削 (``offline=True``, 不整理); 其它片跳过."""
    store = _store(runtime)
    payloads: list[ScrapePayload] = []
    skipped: list[int] = []
    stale: list[int] = []
    wanted = list(dict.fromkeys(body.metadata_ids))
    films = {m.id: m for m in await repo.get_metadata_by_ids(wanted)}  # (fork) 影片一次读完
    for metadata_id in wanted:
        result = await store_api.get_result(store, metadata_id)
        meta = films.get(metadata_id) if result is not None and result["status"] == "differs" else None
        if meta is None:  # (fork) 身份重判冲突的也采用: 结果是沿用站与站的旧标记算的, 没用到重判
            skipped.append(metadata_id)
            continue
        if body.digests is not None and body.digests.get(metadata_id) != (result or {}).get("digest"):
            stale.append(metadata_id)
            continue
        payloads.append(adopt_payload(meta, (result or {}).get("run_id")))
    group = (
        await repo.create_task_group(
            TaskGroupKind.BATCH_SUBMIT, "", {"source": "recompute_adopt", "submissions": len(payloads)}
        )
        if payloads
        else None
    )
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads, group_id=group.id if group else None) if payloads else []
    task_ids = [t.id for t in tasks if t.id is not None]
    logger.info("recompute adopt submitted", submitted=len(task_ids), skipped=len(skipped), stale=len(stale))
    return RecomputeAdoptResponse(submitted=len(task_ids), skipped=skipped, stale=stale, task_ids=task_ids)


@router.post("/rescrape", status_code=202)
async def recompute_rescrape(
    body: RecomputeRescrapeRequest, repo: RepoDep, runtime: RuntimeDep
) -> RecomputeRescrapeResponse:
    """(fork) 批量提交「需要定向重刮」的站: 离线重算只读缓存, 跨站一致性判出选错片的站不能当场联网重取, 结果里记成
    ``sites[站].same_number.status = needs_rescrape``; 这里把那些影片按「只重刮那些站」排成普通刮削 (点名的站强制重新请求并带
    胜出那部片的线索, 其余站只读缓存; 不整理). 联网只发生在这些排出来的任务里, 不在离线重算里.

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    store = _store(runtime)
    if await store_api.get_run(store, body.run_id) is None:
        raise HTTPException(status_code=404, detail="没有这次运行")
    needs = await store_api.list_rescrape_plan(store, body.run_id, body.metadata_ids)
    payloads = []
    queued: dict[int, list[str]] = {}
    skipped: list[int] = []
    for metadata_id, (sites, hint) in needs.items():
        payload = await rescrape_payload_for(repo, metadata_id, only_sites=sites, fresh=True, hint=hint)
        if payload is None:
            skipped.append(metadata_id)
            continue
        payloads.append(payload)
        queued[metadata_id] = sites
    group = (
        await repo.create_task_group(
            TaskGroupKind.BATCH_SUBMIT, "", {"source": "recompute_rescrape", "submissions": len(payloads)}
        )
        if payloads
        else None
    )
    created = await repo.submit_scrape_tasks(payloads, group_id=group.id if group else None) if payloads else []
    task_ids = [task.id for task, _ in created if task.id is not None]
    logger.info(
        "recompute rescrape submitted",
        run_id=body.run_id,
        matched=len(needs),
        submitted=len(task_ids),
        skipped=len(skipped),
    )
    return RecomputeRescrapeResponse(
        matched=len(needs), submitted=len(task_ids), skipped=skipped, sites=queued, task_ids=task_ids
    )
