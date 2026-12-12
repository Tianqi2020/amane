"""第一层来源库的保留期清理: 预览 / 清理、回收包列表、一键还原. 规则见 ``sources/purge.py``."""

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskStatus, TaskType
from ...handlers import SourcesBackfillPayload
from ...sources.purge import PurgeAborted, PurgeError, PurgeNotFound, PurgeRefused, SourcesPurger
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.sources import (
    PurgeReport,
    RestoreReport,
    SourcesBackfillResponse,
    SourcesPurgeListResponse,
    SourcesPurgeRequest,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/sources", tags=["sources"])


def _purger(runtime: RuntimeDep) -> SourcesPurger:
    purger = runtime.sources_purger
    if purger is None:
        raise HTTPException(status_code=503, detail="sources purger unavailable")
    return purger


def _http(exc: PurgeError) -> HTTPException:
    if isinstance(exc, PurgeNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PurgeRefused):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PurgeAborted):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.post("/purge")
async def purge_sources(body: SourcesPurgeRequest, runtime: RuntimeDep, config: ConfigDep) -> PurgeReport:
    """按 ``sources`` 设置清理第一层历史. ``dry_run`` (默认) 只预览; 真清先打回收包、校验无误才删, 之后可还原.

    测试模式开着时拒绝 (409; 预览仍可看, ``blocked`` 给出原因); 第二层读不到时整次中止 (503), 什么都没删.
    """
    settings = config.hot.sources
    purger = _purger(runtime)
    try:
        return await purger.purge(
            retention_months=settings.retention_months, scope=settings.purge_scope, dry_run=body.dry_run
        )
    except PurgeError as exc:
        logger.warning("sources purge refused", dry_run=body.dry_run, reason=str(exc))
        raise _http(exc) from exc


@router.get("/purges")
async def list_source_purges(runtime: RuntimeDep, config: ConfigDep) -> SourcesPurgeListResponse:
    days = config.hot.trash.retention_days
    return SourcesPurgeListResponse(
        purges=await _purger(runtime).list_purges(trash_retention_days=days), trash_retention_days=days
    )


@router.post("/purges/{purge_id}/restore")
async def restore_source_purge(purge_id: int, runtime: RuntimeDep) -> RestoreReport:
    """把回收包里的行按原 id 插回、原文放回; 行 id 已存在的跳过并在结果里列出."""
    try:
        return await _purger(runtime).restore(purge_id)
    except PurgeError as exc:
        logger.warning("sources purge restore refused", purge_id=purge_id, reason=str(exc))
        raise _http(exc) from exc


@router.post("/backfill", status_code=202)
async def backfill_sources(repo: RepoDep) -> SourcesBackfillResponse:
    """提交 ``SOURCES_BACKFILL``: 把现有 ``metadata.raw`` 与第 0 期归档补进来源库 (只读主库, 只写 ``sources.db``).

    可取消、可重跑 (幂等). 已有同类任务在排队或运行时 409. 只经此端点入队, 只能由用户触发.
    """
    active = await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.SOURCES_BACKFILL,), limit=1
    )
    if active:
        raise HTTPException(status_code=409, detail="已有来源库回填任务在排队或运行")
    task = await repo.create_task(task_type=TaskType.SOURCES_BACKFILL, payload=SourcesBackfillPayload())
    assert task.id is not None
    logger.info("sources backfill submitted", task_id=task.id)
    return SourcesBackfillResponse(task_id=task.id)
