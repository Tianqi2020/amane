"""第一层来源库的保留期清理: 预览 / 清理、回收包列表、一键还原. 规则见 ``sources/purge.py``."""

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskType
from ...handlers import SourcesBackfillPayload
from ...sources.purge import (
    BLOCKED_SCOPE_ALL,
    PurgeAborted,
    PurgeError,
    PurgeExpectation,
    PurgeNotFound,
    PurgePackageCorrupt,
    PurgePackageGone,
    PurgePathInvalid,
    PurgeRefused,
    SourcesPurger,
    scope_blocked,
)
from ...sources.safeopen import DatabaseUnavailable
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


def _unavailable(exc: DatabaseUnavailable) -> HTTPException:
    """来源库 / 原文库打不开 (坏库、冷却中) 是服务暂时不可用: 503, 不是 500."""
    logger.warning("sources db unavailable", reason=str(exc))
    return HTTPException(status_code=503, detail=str(exc))


def _http(exc: PurgeError) -> HTTPException:
    """包不在了 410; 路径不合法 400; 包校验失败 / 规则不让做 (含预览对不上) 409; 清理记录不存在 404; 第二层读不到等其余中止 503."""
    if isinstance(exc, PurgeNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PurgePackageGone):
        return HTTPException(status_code=410, detail=str(exc))
    if isinstance(exc, PurgePathInvalid):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, PurgeRefused | PurgePackageCorrupt):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PurgeAborted):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.post("/purge")
async def purge_sources(body: SourcesPurgeRequest, runtime: RuntimeDep, config: ConfigDep) -> PurgeReport:
    """按 ``sources`` 设置清理第一层历史. ``dry_run`` (默认) 只预览; 真清先打回收包、校验无误才删, 之后可还原.

    测试模式开着时拒绝 (409; 预览仍可看, ``blocked`` 给出原因); 第二层读不到时整次中止 (503), 什么都没删.
    清理范围是 ``all`` (还没等到用户确认) 时真清一律 409, 预览的 ``blocked`` 标 ``scope_all_unconfirmed``.
    真清必须带预览得到的 ``cutoff`` / ``scope`` / ``snapshots`` / ``resource_fetches`` / ``ids_digest`` / ``retention_months``: 后端按同一个分界时刻重算,
    条数或待删行的 id 集合摘要对不上 409, 什么都没删.
    """
    settings = config.hot.sources
    purger = _purger(runtime)
    try:
        if body.dry_run:
            report = await purger.purge(
                retention_months=settings.retention_months, scope=settings.purge_scope, dry_run=True
            )
            if report.blocked is None and (blocked := scope_blocked(settings.purge_scope)) is not None:
                report.blocked = blocked
            return report
        if scope_blocked(settings.purge_scope) == BLOCKED_SCOPE_ALL:
            raise PurgeRefused("清理范围 all 还没等到用户确认, 不执行真清 (请改回 superseded_only)")
        assert (
            body.cutoff is not None
            and body.scope is not None
            and body.snapshots is not None
            and body.resource_fetches is not None
            and body.ids_digest is not None
            and body.retention_months is not None
        )
        return await purger.purge(
            retention_months=settings.retention_months,
            scope=settings.purge_scope,
            expect=PurgeExpectation(
                cutoff=body.cutoff,
                scope=body.scope,
                snapshots=body.snapshots,
                resource_fetches=body.resource_fetches,
                ids_digest=body.ids_digest,
                retention_months=body.retention_months,
            ),
        )
    except PurgeError as exc:
        logger.warning("sources purge refused", dry_run=body.dry_run, reason=str(exc))
        raise _http(exc) from exc
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc


@router.get("/purges")
async def list_source_purges(runtime: RuntimeDep, config: ConfigDep) -> SourcesPurgeListResponse:
    days = config.hot.trash.retention_days
    purger = _purger(runtime)
    try:
        return SourcesPurgeListResponse(
            purges=await purger.list_purges(trash_retention_days=days),
            trash_retention_days=days,
            unrecorded_packages=await purger.list_unrecorded_packages(),
        )
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc


@router.post("/purges/{purge_id}/restore")
async def restore_source_purge(purge_id: int, runtime: RuntimeDep) -> RestoreReport:
    """把回收包里的行按原 id 插回、原文放回; 行 id 已存在的跳过并在结果里列出.

    包不在了 410; 路径不合法 400; 包与记下的哈希对不上 / 读不出来 409; 已还原或已到期 409; 没有这条记录 404.
    """
    try:
        return await _purger(runtime).restore(purge_id)
    except PurgeError as exc:
        logger.warning("sources purge restore refused", purge_id=purge_id, reason=str(exc))
        raise _http(exc) from exc
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc


@router.post("/backfill", status_code=202)
async def backfill_sources(repo: RepoDep) -> SourcesBackfillResponse:
    """提交 ``SOURCES_BACKFILL``: 把现有 ``metadata.raw`` 与第 0 期归档补进来源库 (只读主库, 只写 ``sources.db``).

    可取消、可重跑 (幂等). 已有同类任务在排队或运行时 409 (查与建在同一个事务里, 并发提交只会成功一个).
    只经此端点入队, 只能由用户触发.
    """
    task = await repo.create_task_if_none_active(TaskType.SOURCES_BACKFILL, SourcesBackfillPayload())
    if task is None:
        raise HTTPException(status_code=409, detail="已有来源库回填任务在排队或运行")
    assert task.id is not None
    logger.info("sources backfill submitted", task_id=task.id)
    return SourcesBackfillResponse(task_id=task.id)
