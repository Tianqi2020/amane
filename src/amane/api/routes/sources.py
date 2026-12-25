"""第一层来源库的清理: 保留期清理与重复页面记录 (预览 / 执行)、回收包列表、一键还原. 规则见 ``sources/purge.py``."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import TaskStatus, TaskType
from ...enum_text import category_text  # (fork)
from ...handlers import ScrapePayload, SourcesBackfillPayload, SourcesPagesCheckPayload
from ...handlers.models import PagesCheckItemRow
from ...parsing import ContentType
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...sources import runtime as sources_runtime
from ...sources.pages_check import (
    CATEGORIES,
    RESCRAPABLE,
    PagesCheckReport,
    cached_report,
    check_pages,
    remember_report,
)
from ...sources.purge import (
    PurgeAborted,
    PurgeError,
    PurgeExpectation,
    PurgeNotFound,
    PurgePackageCorrupt,
    PurgePackageGone,
    PurgePathInvalid,
    PurgeRefused,
    SourcesPurger,
)
from ...sources.purge_dedupe import PageDedupeExpectation, PageDedupeReport
from ...sources.safeopen import DatabaseUnavailable
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.sources import (
    PagesCheckItemsResponse,
    PagesCheckRescrapeRequest,
    PagesCheckRescrapeResponse,
    PurgeReport,
    RestoreReport,
    SourcesBackfillResponse,
    SourcesPagesCheckResponse,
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
    清理范围由设置 ``sources.purge_scope`` 决定 (``superseded_only`` 只清被替换的旧版本, ``all`` 连超期没再出现的当前版本也清; 第二层还在引用的快照与回填来的唯一最新一份始终保留).
    真清必须带预览得到的 ``cutoff`` / ``scope`` / ``snapshots`` / ``resource_fetches`` / ``ids_digest`` / ``retention_days``: 后端按同一个分界时刻重算,
    条数或待删行的 id 集合摘要对不上 409, 什么都没删.
    """
    settings = config.hot.sources
    purger = _purger(runtime)
    try:
        if body.dry_run:
            return await purger.purge(retention_days=settings.retention_days, scope=settings.purge_scope, dry_run=True)
        assert (
            body.cutoff is not None
            and body.scope is not None
            and body.snapshots is not None
            and body.resource_fetches is not None
            and body.ids_digest is not None
            and body.retention_days is not None
        )
        return await purger.purge(
            retention_days=settings.retention_days,
            scope=settings.purge_scope,
            expect=PurgeExpectation(
                cutoff=body.cutoff,
                scope=body.scope,
                snapshots=body.snapshots,
                resource_fetches=body.resource_fetches,
                ids_digest=body.ids_digest,
                retention_days=body.retention_days,
            ),
        )
    except PurgeError as exc:
        logger.warning("sources purge refused", dry_run=body.dry_run, reason=str(exc))
        raise _http(exc) from exc
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc


@router.post("/duplicate-pages/preview")
async def preview_duplicate_pages(runtime: RuntimeDep) -> PageDedupeReport:
    """只读预览重复页面记录 (本机镜像库重查追加、与更早一行完全相同的 ``page_fetches``): 行数、快照数、样例."""
    try:
        return await _purger(runtime).preview_page_duplicates()
    except PurgeError as exc:
        raise _http(exc) from exc
    except DatabaseUnavailable as exc:
        raise _unavailable(exc) from exc


@router.post("/duplicate-pages/remove")
async def remove_duplicate_pages(body: PageDedupeExpectation, runtime: RuntimeDep) -> PageDedupeReport:
    """清掉重复页面记录: 先打回收包校验无误才删, 之后可在回收包列表里还原.

    要带预览的 ``page_fetches`` / ``ids_digest``; 对不上 409; 要删的行不满足删除前核对 503. 失败什么都不删.
    """
    try:
        return await _purger(runtime).dedupe_pages(expect=body)
    except PurgeError as exc:
        logger.warning("sources duplicate pages removal refused", reason=str(exc))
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
async def backfill_sources(
    repo: RepoDep, config: ConfigDep, body: SourcesBackfillPayload | None = None
) -> SourcesBackfillResponse:
    """提交 ``SOURCES_BACKFILL``: 把现有 ``metadata.raw`` 与第 0 期归档补进来源库 (只读主库, 只写 ``sources.db``).

    可取消、可重跑 (幂等). 已有同类任务在排队或运行时 409 (查与建在同一个事务里, 并发提交只会成功一个).
    只经此端点入队, 只能由用户触发. 请求体可选: ``site_keys`` 限定站点 (补存量旧 NFO 用 ``["local_nfo"]``; 不限站点的全量重跑会把 raw 里处理过的值写进第一层),
    ``include_archive`` / ``include_resources`` 关掉对应步骤, ``read_nfo_files`` (读磁盘旧 NFO) 与 ``r18dev_recheck`` (重查本机镜像库) 默认关.

    (fork) 只给程序 / 脚本用 (一次性回填), 界面没有入口.
    """
    payload = body or SourcesBackfillPayload()
    if not payload.site_keys and not payload.all_sites:
        raise HTTPException(
            status_code=422,
            detail="不限定站点的全量回填会把 raw 里处理过的值写进第一层: 要限定 site_keys, 或显式传 all_sites=true",
        )
    task = await repo.create_task_if_none_active(
        TaskType.SOURCES_BACKFILL,
        payload,
        priority=interactive_priority(config.hot, TaskType.SOURCES_BACKFILL),  # (fork) 交互任务提档
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有来源库回填任务在排队或运行")
    assert task.id is not None
    logger.info("sources backfill submitted", task_id=task.id)
    return SourcesBackfillResponse(task_id=task.id)


@router.post("/pages-check", status_code=202)
async def check_source_pages(repo: RepoDep, config: ConfigDep) -> SourcesPagesCheckResponse:
    """提交 ``SOURCES_PAGES_CHECK``: 只读核对页面哈希在原文库里有没有正文、当前快照有没有页面 (各类结果见 ``sources/pages_check.py``).

    只写任务结果, 不改来源库 / 原文库; 已有同类任务在排队或运行时 409.
    """
    task = await repo.create_task_if_none_active(
        TaskType.SOURCES_PAGES_CHECK,
        SourcesPagesCheckPayload(),
        priority=interactive_priority(config.hot, TaskType.SOURCES_PAGES_CHECK),
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有页面核对任务在排队或运行")
    assert task.id is not None
    return SourcesPagesCheckResponse(task_id=task.id)


@router.get("/pages-check/{task_id}/items")
async def source_pages_check_items(
    task_id: int,
    repo: RepoDep,
    category: str | None = None,
    site: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 100,
) -> PagesCheckItemsResponse:
    """核对明细的一页. 任务本身只存每类前 500 条, 完整列表在这里实时核对取出 (不另建表); ``task_id`` 必须是一次页面核对任务."""
    task = await repo.get_task(task_id)
    if task is None or task.type != TaskType.SOURCES_PAGES_CHECK:
        raise HTTPException(status_code=404, detail="没有这个页面核对任务")
    if category is not None and category not in CATEGORIES:
        raise HTTPException(status_code=422, detail=f"未知类别: {category}")
    store = sources_runtime.get_store()
    if store is None:
        raise HTTPException(status_code=503, detail="来源库未启用")
    full = cached_report(task_id)
    if full is None:  # 进程重启过 / 缓存被挤掉: 重跑一遍并记下, 之后翻页不再重跑
        full = await check_pages(store, limit=None)
        remember_report(task_id, full)
    wanted = [i for i in full.items if category in (None, i.category) and site in (None, i.site_key)]
    first = (page - 1) * page_size
    report = PagesCheckReport(counts=full.counts, items=wanted[first : first + page_size])
    total = sum(
        n
        for c, by_site in report.counts.items()
        if category in (None, c)
        for s, n in by_site.items()
        if site in (None, s)
    )
    return PagesCheckItemsResponse(
        task_id=task_id,
        total=total,
        page=page,
        page_size=page_size,
        items=[
            PagesCheckItemRow(
                category=i.category,
                site_key=i.site_key,
                subject_kind=i.subject_kind,
                subject_key=i.subject_key,
                snapshot_id=i.snapshot_id,
                metadata_id=i.metadata_id,
                page_sha256=i.page_sha256,
                url=i.url,
            )
            for i in report.items
        ],
    )


@router.post("/pages-check/rescrape", status_code=202)
async def rescrape_pages_check_items(
    req: PagesCheckRescrapeRequest, repo: RepoDep, runtime: RuntimeDep
) -> PagesCheckRescrapeResponse:
    """按站补抓核对出的缺口 (会联网, 由用户在界面点): 对影片排刮削, 只有 ``site`` 发请求 (绕过失败冷却), 其余站只用库里的快照; 不落盘、不整理.
    只补影片 (演员快照不在此列); 同一部片只排一次, 已有排队中或运行中的刮削的番号跳过. 每次最多 ``limit`` 部 (默认 50, 上限 500).
    账号被站点临时停用或登录熔断时直接拒绝 (409), 同补抓站点缺口."""
    if req.category not in RESCRAPABLE:
        raise HTTPException(status_code=422, detail=f"这一类不用补抓: {category_text(req.category)}")
    base = req.site.split(":", 1)[0]
    usable = runtime.sessions is not None and bool(runtime.sessions.open_accounts(base))  # (fork) 多账号站
    if not usable and runtime.sessions is not None and runtime.sessions.suspension(base) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"{base} 账号被站点临时停用 (恢复时间前不请求, 重新导入 Cookie 无效): 等到期自动恢复",
        )
    session = runtime.sessions.get(base) if runtime.sessions is not None else None
    if not usable and session is not None and session.circuit_open():
        raise HTTPException(status_code=409, detail=f"{base} 登录已失效 (熔断中): 先更新 Cookie 或手动重试")
    store = sources_runtime.get_store()
    if store is None:
        raise HTTPException(status_code=503, detail="来源库未启用")
    report = await check_pages(store, category=req.category, site=req.site, limit=None)
    ids: list[int] = []
    for item in report.items:
        if item.subject_kind == "movie" and item.metadata_id is not None and item.metadata_id not in ids:
            ids.append(item.metadata_id)
    active = {
        (str(t.payload.get("number")), str(t.payload.get("variant") or ""))
        for t in await repo.find_tasks(task_types=[TaskType.SCRAPE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING])
    }
    payloads: list[ScrapePayload] = []
    for metadata_id in ids:
        if len(payloads) >= req.limit:
            break
        meta = await repo.get_metadata(metadata_id)
        if meta is None or (meta.number, meta.variant or "") in active:
            continue
        payloads.append(
            ScrapePayload(
                number=meta.number,
                content_type=ContentType(meta.content_type),
                variant=meta.variant or "",
                fresh_sites=[base],
                only_sites=[base],
                no_organize=True,
            )
        )
    if req.dry_run:  # (fork)
        return PagesCheckRescrapeResponse(submitted=len(payloads), task_ids=[])
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads) if payloads else []
    task_ids = [t.id for t in tasks if t.id is not None]
    logger.info("pages check rescrape submitted", site=req.site, category=req.category, submitted=len(task_ids))
    return PagesCheckRescrapeResponse(submitted=len(task_ids), task_ids=task_ids)
