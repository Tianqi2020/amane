"""加入下载 (fork): 下载列表的增删查, 交给论坛搜索 (马上开始 / 加入定时任务), 重新搜索.

「加入」只把片放进列表并排 JavLibrary「我想要」的写入, 不触发搜索; 搜索只在用户选了「马上开始」或「加入定时任务」之后发生 (用户 12-18).
说明见 docs/dev/downloads.md.
"""

from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...cloud115.classify import Cloud115Category, match_key
from ...cloud115.versions import Versions
from ...db.cloud115_models import Cloud115JobKind, Cloud115JobStatus
from ...db.models import TaskStatus, TaskType
from ...db.repos.downloads import STATUS_ACTIVE
from ...downloads.briefs import build_briefs, forum_task_running
from ...downloads.service import MODE_SCHEDULED, DownloadService
from ...forum.auto import next_run_at
from ...forum.codes import number_key
from ...handlers import ForumSearchPayload
from ...scheduler.interactive import interactive_priority
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.downloads import (
    DownloadActionResponse,
    DownloadActionResult,
    DownloadAddRequest,
    DownloadByNumberResponse,
    DownloadForumInfo,
    DownloadItem,
    DownloadListResponse,
    DownloadNumbersRequest,
    DownloadStartRequest,
)
from .cloud115_jobs import job_item

logger = structlog.get_logger()

router = APIRouter(prefix="/downloads", tags=["downloads"])

_ACTIVE_TASK = (TaskStatus.QUEUED, TaskStatus.RUNNING)


def _service(repo: RepoDep, config: ConfigDep) -> DownloadService:
    return DownloadService(repo, lambda: config.hot.forum)


def _before(moment: datetime, start: datetime | None) -> bool:
    return start is not None and moment.replace(tzinfo=UTC) < start.replace(tzinfo=UTC)


def _response(results: list, task_id: int | None = None) -> DownloadActionResponse:
    return DownloadActionResponse(
        results=[DownloadActionResult(number=r.number, result=r.result) for r in results], task_id=task_id
    )


@router.get("")
async def list_downloads(
    repo: RepoDep,
    config: ConfigDep,
    runtime: RuntimeDep,
    status: Annotated[
        list[str] | None, Query(description="只要这些状态的请求 (active / canceled / done); 默认只给进行中的")
    ] = None,
) -> DownloadListResponse:
    statuses = status or [STATUS_ACTIVE]
    rows = await repo.download_list(statuses)
    cfg = config.hot.forum
    briefs, library = await build_briefs(repo, (r.number for r in rows), cfg)
    titles = await repo.download_titles(r.number for r in rows)
    keys = {row.number: match_key(row.number) for row in rows}
    stored = {
        found.match_key
        for found in await repo.cloud115_for_keys(set(keys.values()))
        if found.category in (Cloud115Category.VIDEO, Cloud115Category.ARCHIVE)
    }
    jobs = await repo.cloud115_last_jobs(set(keys.values()), [Cloud115JobKind.CLOUD, Cloud115JobKind.FETCH])
    live = runtime.cloud115_jobs.live if runtime.cloud115_jobs is not None else {}
    versions = Versions.from_config(config.hot.cloud115)
    items = []
    for row in rows:
        job = jobs.get(keys[row.number])
        if job is not None and job.status == Cloud115JobStatus.DONE and _before(job.created_at, row.created_at):
            job = None  # 上次下载时的
        brief = briefs[row.number]
        info = library.get(row.number)
        items.append(
            DownloadItem(
                **brief.model_dump(),
                number=row.number,
                title=titles.get(row.number),
                metadata_id=row.metadata_id or (info.metadata_id if info else None),
                source=row.source,
                search_mode="scheduled" if row.search_mode == MODE_SCHEDULED else "listed",
                discarded=bool(info and info.discarded),
                in_library=bool(info and info.has_video),
                on_cloud115=keys[row.number] in stored,
                transfer=job_item(job, live.get(job.id or 0), versions) if job is not None else None,
                created_at=row.created_at,
                done_at=row.done_at,
                canceled_at=row.canceled_at,
            )
        )
    hub = runtime.forum
    now = datetime.now(UTC)
    return DownloadListResponse(
        items=items,
        total=len(items),
        counts=await repo.download_counts(),
        forum=DownloadForumInfo(
            enabled=cfg.enabled,
            cron=cfg.cron,
            cron_local=cfg.cron_local,
            next_auto_run=next_run_at(cfg.cron, now, cfg.cron_local) if cfg.enabled else None,
            running=await forum_task_running(repo),
            login_state=(hub.state.get().status.value if hub is not None else "unknown"),
        ),
    )


@router.get("/by-number/{number}")
async def get_download_by_number(number: str, repo: RepoDep, config: ConfigDep) -> DownloadByNumberResponse:
    """一部片的下载请求摘要与片库现状 (影片详情页按钮用); 没有请求时 ``download`` 为空."""
    key = number_key(number)
    briefs, library = await build_briefs(repo, [key], config.hot.forum)
    info = library.get(key)
    return DownloadByNumberResponse(
        number=key,
        discarded=bool(info and info.discarded),
        in_library=bool(info and info.has_video),
        archived=bool(info and info.archived),
        cloud_only=bool(info and info.cloud_only),
        download=briefs.get(key),
    )


@router.post("", status_code=202)
async def add_downloads(req: DownloadAddRequest, repo: RepoDep, config: ConfigDep) -> DownloadActionResponse:
    """加入下载列表. 片库里已有这部片的视频 -> ``in_library`` (要换版本先弃置); 弃置了且 115 上有存档 -> ``archived`` (撤销弃置取回);
    没弃置但 115 上有视频或压缩包 -> ``on_cloud``;
    其余弃置过的片按「重下」加入."""
    results = await _service(repo, config).add(req.numbers, req.source)
    return _response(results)


@router.post("/cancel")
async def cancel_downloads(req: DownloadNumbersRequest, repo: RepoDep, config: ConfigDep) -> DownloadActionResponse:
    """取消下载: 追踪项还原 / 删除 (已抽出的链接留在清单), 我们写的 JavLibrary「我想要」排队撤掉."""
    return _response(await _service(repo, config).cancel(req.numbers))


@router.post("/research")
async def research_downloads(req: DownloadNumbersRequest, repo: RepoDep, config: ConfigDep) -> DownloadActionResponse:
    """重新搜索 (没找到 / 链接失效时用): 放回「只在列表里」的待搜状态, 由「马上开始」或定时任务再搜."""
    return _response(await _service(repo, config).research(req.numbers))


@router.post("/start", status_code=202)
async def start_downloads(req: DownloadStartRequest, repo: RepoDep, config: ConfigDep) -> DownloadActionResponse:
    """把列表里的番号交给论坛: ``now`` 马上排一个只搜这些番号的论坛任务; ``schedule`` 只加入追踪, 等定时任务 (设置 → 论坛下载).

    论坛总开关关着时 409 ``forum_disabled`` (界面先问要不要开启定时任务), 登录状态不在这里拦 (任务会按登录失效如实报告)."""
    if not config.hot.forum.enabled:
        raise HTTPException(status_code=409, detail="forum_disabled")
    results = await _service(repo, config).schedule(req.numbers)
    task_id: int | None = None
    scheduled = [r.number for r in results if r.result == MODE_SCHEDULED]
    if req.mode == "now" and scheduled:
        task = await repo.create_task_if_none_active(
            TaskType.FORUM_SEARCH,
            ForumSearchPayload(numbers=scheduled),
            priority=interactive_priority(config.hot, TaskType.FORUM_SEARCH),
        )
        task_id = task.id if task is not None else None
        if task is None:
            logger.info("download start now: forum task already queued, numbers wait for it", count=len(scheduled))
    logger.info("downloads started", mode=req.mode, count=len(scheduled), task_id=task_id)
    return _response(results, task_id)


@router.delete("/{number}")
async def cancel_download(number: str, repo: RepoDep, config: ConfigDep) -> DownloadActionResponse:
    results = await _service(repo, config).cancel([number])
    if results and results[0].result == "not_active":
        raise HTTPException(status_code=404, detail="没有进行中的下载请求")
    return _response(results)
