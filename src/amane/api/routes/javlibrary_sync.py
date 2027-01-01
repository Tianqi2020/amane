"""JavLibrary 状态同步 (fork): 状态、手动触发、差异与决定、决定历史、读 Emby 播放记录、想要清单."""

import csv
import io
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Response

from ...crawlers.registry import registry
from ...crawlers.sites.javlibrary import JavLibraryCrawler
from ...db import TaskStatus
from ...db.models import TaskType
from ...db.repos import DecisionRow
from ...db.repos.javlibrary_diff import DECISION_PENDING
from ...downloads.service import DownloadService
from ...handlers import JavlibrarySyncPayload, JavlibrarySyncResult
from ...javlibrary_sync import gateway as sync_gateway
from ...javlibrary_sync.codes import fold_key
from ...javlibrary_sync.diffs import CLOUD_WRITES, DiffAction, DiffCategory, Marks
from ...javlibrary_sync.review import (
    DiffRow,
    StaleDiffs,
    actions_for,
    decide,
    review,
    snapshot,
    sync_all_writes,
    with_details,
)
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.javlibrary_sync import (
    AccountWriteCounts,
    DecisionGroup,
    DecisionHistoryResponse,
    DecisionItem,
    DecisionRequest,
    DecisionResponse,
    DiffItem,
    DiffListResponse,
    HistoryDeleteRequest,
    HistoryDeleteResponse,
    HistoryGroupBy,
    JavlibrarySyncLastRun,
    JavlibrarySyncRunResponse,
    JavlibrarySyncStatus,
    MarkFlags,
    WantedItem,
    WantedListResponse,
)
from ..support.queued_held import queued_held

logger = structlog.get_logger()

router = APIRouter(prefix="/javlibrary-sync", tags=["javlibrary-sync"])

SITE = "javlibrary"
_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)

_CATEGORY_LABELS = {
    DiffCategory.OWNED_LOCAL_ONLY: "本地拥有、账号没标",
    DiffCategory.OWNED_CLOUD_ONLY: "账号标了拥有、本地没有",
    DiffCategory.WATCHED_LOCAL_ONLY: "本地看过、账号没标",
    DiffCategory.WATCHED_CLOUD_ONLY: "账号标了看过、本地没有记录",
    DiffCategory.WANTED_CLOUD_ONLY: "账号想要、本地没加",
    DiffCategory.WANTED_LOCAL_ONLY: "本地想要、账号没标",
    DiffCategory.WANTED_CLOUD_OWNED: "账号想要、本地已拥有",
}
_NOTE_LABELS = {
    "metadata_only": "库里只有资料",
    "discarded": "已弃置",
    "pack_uploaded": "弃置包已传 115",
    "deleted_marked": "删过的片 (有删除归档)",
    "ledger_written": "以前由本软件标过",
    "watched_from_emby": "看过来自 Emby, 随 Emby 变",
}


def _base_url(config: ConfigDep) -> str:
    site = config.hot.scraping.site_config.get(SITE)
    if site is not None and site.base_url:
        return site.base_url.rstrip("/")
    cls = registry.get(SITE)
    return (cls or JavLibraryCrawler).profile().base_url.rstrip("/")  # (fork) 地址只写在站点类里


async def _last_runs(repo: RepoDep) -> tuple[JavlibrarySyncLastRun | None, JavlibrarySyncLastRun | None]:
    """(最近一次同步, 最近一次单独读 Emby)."""
    sync: JavlibrarySyncLastRun | None = None
    emby: JavlibrarySyncLastRun | None = None
    for task in await repo.list_tasks(task_types=[TaskType.JAVLIBRARY_SYNC], limit=20):
        if task.id is None:
            continue
        run = JavlibrarySyncLastRun(
            task_id=task.id,
            status=task.status,
            finished_at=task.finished_at,
            error=task.error,
            result=JavlibrarySyncResult.model_validate(task.result) if task.result else None,
        )
        if task.payload.get("emby_only"):
            emby = emby or run
        else:
            sync = sync or run
    return sync, emby


@router.get("/status")
async def javlibrary_sync_status(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> JavlibrarySyncStatus:
    cfg = config.hot.javlibrary_sync
    active = await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.JAVLIBRARY_SYNC])
    # 运行时界面每几秒拉一次: 不做差异比对, 账号清单时间直接读快照
    found = None if active else await review(repo, details=False)
    last_run, last_emby = await _last_runs(repo)
    return JavlibrarySyncStatus(
        enabled=cfg.enabled,
        cron=cfg.cron,
        running=bool(active),
        held=queued_held(active, runtime, config),
        write_locked=not sync_gateway.FAVORITE_TYPE_VERIFIED,
        test_mode=config.hot.test_mode.enabled,
        ledger_total=await repo.javlibrary_ledger_count(),
        wanted_count=await repo.javlibrary_wanted_count(),
        cloud_read_at=await repo.javlibrary_remote_read_at() if found is None else found.read_at,
        emby_configured=config.hot.media_server.enabled,
        diff_total=None if found is None else len(found.rows),
        pending_total=await repo.javlibrary_decision_count(DECISION_PENDING),
        last_run=last_run,
        last_emby=last_emby,
    )


async def _submit(repo: RepoDep, config: ConfigDep, payload: JavlibrarySyncPayload) -> JavlibrarySyncRunResponse:
    task = await repo.create_task_if_none_active(
        TaskType.JAVLIBRARY_SYNC,
        payload,
        priority=interactive_priority(config.hot, TaskType.JAVLIBRARY_SYNC),  # (fork) 交互任务提档
    )
    if task is None or task.id is None:
        raise HTTPException(status_code=409, detail="已有同步任务在排队或运行")
    logger.info("javlibrary sync submitted", task_id=task.id, emby_only=payload.emby_only)
    return JavlibrarySyncRunResponse(task_id=task.id)


@router.post("/run", status_code=202)
async def run_javlibrary_sync(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncRunResponse:
    """立即同步. 总开关关着 409; 已有同步任务在排队或运行时 409."""
    if not config.hot.javlibrary_sync.enabled:
        raise HTTPException(status_code=409, detail="JavLibrary 同步未启用")
    return await _submit(repo, config, JavlibrarySyncPayload())


@router.post("/emby-watched", status_code=202)
async def read_emby_watched(repo: RepoDep, config: ConfigDep) -> JavlibrarySyncRunResponse:
    """只读一次 Emby 的播放记录 (不碰 JavLibrary). 媒体服务器没启用 409; 已有同步任务 409."""
    if not config.hot.media_server.enabled:
        raise HTTPException(status_code=409, detail="没有启用媒体服务器")
    return await _submit(repo, config, JavlibrarySyncPayload(emby_only=True))


def _flags(marks: Marks) -> MarkFlags:
    return MarkFlags(owned=marks.owned, watched=marks.watched, wanted=marks.wanted)


def _diff_item(row: DiffRow, base: str) -> DiffItem:
    return DiffItem(
        number=row.number,
        category=row.category,
        local=_flags(row.local),
        cloud=_flags(row.cloud),
        title=row.title,
        video_code=row.video_code,
        url=f"{base}/cn/?v={row.video_code}" if row.video_code else None,
        notes=list(row.notes),
        skipped=row.skipped,
        actions=sorted(actions_for(row), key=list(DiffAction).index),
    )


@router.get("/diffs")
async def javlibrary_diffs(
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    category: DiffCategory | None = None,
    include_skipped: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DiffListResponse:
    """账号 (上次读到的) 与本地三种状态的不一致."""
    found = await review(repo, include_skipped=include_skipped, details=False)
    counts = dict.fromkeys(DiffCategory, 0)
    actionable = dict.fromkeys(DiffCategory, 0)
    for row in found.rows:
        counts[row.category] += 1
        if not row.skipped:
            actionable[row.category] += 1
    rows = [r for r in found.rows if category is None or r.category is category]
    # 只给当前页取片名与辅助信息
    page = (
        await with_details(repo, found.local, rows[offset : offset + limit], archive=runtime.deleted_archive)
        if found.local
        else []
    )
    base = _base_url(config)
    pending = await repo.javlibrary_decisions([DECISION_PENDING])
    return DiffListResponse(
        cloud_read_at=found.read_at,
        items=[_diff_item(row, base) for row in page],
        total=len(rows),
        counts=counts,
        actionable=actionable,
        clearable_watched=sum(
            1
            for r in found.rows
            if r.category is DiffCategory.WATCHED_LOCAL_ONLY and not r.skipped and DiffAction.TO_LOCAL in actions_for(r)
        ),
        pending_total=len(pending),
        pending_writes=len(
            {
                (fold_key(d.number), CLOUD_WRITES.get((DiffCategory(d.category), DiffAction(d.action))) or d.id)
                for d in pending
            }
        ),
        sync_all=AccountWriteCounts(**asdict(sync_all_writes(found.rows))),
        snapshots={  # (fork)
            "all": snapshot(found.rows),
            **{c.value: snapshot(found.rows, c) for c in DiffCategory},
        },
    )


def _marks_text(marks: Marks) -> str:
    names = [n for n, on in (("拥有", marks.owned), ("看过", marks.watched), ("想要", marks.wanted)) if on]
    return "、".join(names) or "无"


def _csv_cell(text: str) -> str:
    """表格软件会把这些开头的单元格当公式."""
    return f"'{text}" if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


@router.get("/diffs.csv", response_class=Response, responses={200: {"content": {"text/csv": {}}}})
async def javlibrary_diffs_csv(
    repo: RepoDep, runtime: RuntimeDep, category: DiffCategory | None = None, include_skipped: bool = False
) -> Response:
    """差异列表导出 (UTF-8 带 BOM, 表格软件直接打开不乱码)."""
    found = await review(repo, include_skipped=include_skipped, archive=runtime.deleted_archive)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["番号", "类别", "本地状态", "账号状态", "片名", "站内编号", "辅助信息", "决定"])
    for row in found.rows:
        if category is not None and row.category is not category:
            continue
        writer.writerow(
            [
                _csv_cell(cell)
                for cell in (
                    row.number,
                    _CATEGORY_LABELS[row.category],
                    _marks_text(row.local),
                    _marks_text(row.cloud),
                    row.title or "",
                    row.video_code or "",
                    "; ".join(_NOTE_LABELS.get(n, n) for n in row.notes),
                    "忽略" if row.skipped else "",
                )
            ]
        )
    return Response(
        content=("\ufeff" + out.getvalue()).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="javlibrary-diffs.csv"'},
    )


@router.post("/decisions")
async def decide_diffs(req: DecisionRequest, repo: RepoDep, config: ConfigDep) -> DecisionResponse:
    """记下用户的决定并做本地动作; 要写账号的排进待办, 由下一次同步任务执行."""
    if sum((req.items is not None, req.category is not None, req.all)) != 1:
        raise HTTPException(status_code=422, detail="items / category / all 三选一")
    if req.items is None and req.seen is None:  # (fork)
        raise HTTPException(status_code=422, detail="整类 / 全部决定要带上看到的清单版本 (seen)")
    try:
        result = await decide(
            repo,
            DownloadService(repo, lambda: config.hot.forum),
            req.action,
            items=[(ref.number, ref.category) for ref in req.items] if req.items is not None else None,
            category=req.category,
            seen=req.seen,
        )
    except StaleDiffs as exc:  # (fork)
        raise HTTPException(status_code=409, detail="差异清单在你看过之后变了, 请看过新清单再决定") from exc
    return DecisionResponse(
        batch_id=result.batch_id,
        recorded=result.recorded,
        pending=result.pending,
        not_applicable=result.not_applicable,
    )


def _group_key(row: DecisionRow, group: HistoryGroupBy, tz_offset: int) -> str:
    if group is HistoryGroupBy.MOVIE:
        return fold_key(row.number)
    if group is HistoryGroupBy.BATCH:
        return row.batch_id
    return (row.decided_at + timedelta(minutes=tz_offset)).date().isoformat()


def _grouped(rows: Sequence[DecisionRow], group: HistoryGroupBy, tz_offset: int) -> dict[str, list[DecisionRow]]:
    """``rows`` 按决定时间新到旧, 组也按组里最新的时间排."""
    groups: dict[str, list[DecisionRow]] = {}
    for row in rows:
        groups.setdefault(_group_key(row, group, tz_offset), []).append(row)
    return groups


def _decision_item(row: DecisionRow) -> DecisionItem:
    write = CLOUD_WRITES.get((DiffCategory(row.category), DiffAction(row.action)))
    return DecisionItem(
        write=None if write is None else f"{write[0].value}:{'add' if write[1] else 'remove'}",
        id=row.id,
        batch_id=row.batch_id,
        number=row.number,
        category=DiffCategory(row.category),
        action=DiffAction(row.action),
        decided_at=row.decided_at,
        status=row.status,
        error=row.error,
        finished_at=row.finished_at,
    )


@router.get("/decisions/history")
async def decision_history(
    repo: RepoDep,
    group: HistoryGroupBy = HistoryGroupBy.BATCH,
    tz_offset: Annotated[int, Query(ge=-1440, le=1440, description="本地时间比 UTC 快的分钟数")] = 0,
    status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DecisionHistoryResponse:
    """决定历史, 按片 / 按次 / 按天分组; 分页按组."""
    rows = await repo.javlibrary_decisions([status] if status else None)
    groups = list(_grouped(rows, group, tz_offset).items())
    page = groups[offset : offset + limit]
    return DecisionHistoryResponse(
        groups=[
            DecisionGroup(
                key=items[0].number if group is HistoryGroupBy.MOVIE else key,
                decided_at=_newest(items),
                items=[_decision_item(r) for r in items],
            )
            for key, items in page
        ],
        total=len(groups),
        pending_total=await repo.javlibrary_decision_count(DECISION_PENDING),
    )


def _newest(rows: Sequence[DecisionRow]) -> datetime:
    return max(r.decided_at for r in rows)


@router.delete("/decisions/history")
async def delete_decision_history(req: HistoryDeleteRequest, repo: RepoDep) -> HistoryDeleteResponse:
    """清掉决定记录 (下次会再问; 清掉待执行的等于取消). 已经做过的动作不回退."""
    by_group = req.group is not None and req.keys is not None
    if sum((req.ids is not None, by_group, req.all)) != 1:
        raise HTTPException(status_code=422, detail="ids / group+keys / all 三选一")
    if req.ids is not None:
        ids = req.ids
    else:
        rows = await repo.javlibrary_decisions()
        if req.group is not None and req.keys is not None:
            keys = {fold_key(k) for k in req.keys} if req.group is HistoryGroupBy.MOVIE else set(req.keys)
            rows = [r for r in rows if _group_key(r, req.group, req.tz_offset) in keys]
        ids = [r.id for r in rows]
    removed = await repo.javlibrary_decisions_delete(ids)
    logger.info("javlibrary decision history cleared", removed=removed)
    return HistoryDeleteResponse(removed=removed)


@router.get("/wanted")
async def javlibrary_wanted(
    repo: RepoDep,
    config: ConfigDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WantedListResponse:
    """账号上点了「我想要」的片 (番号、站内编号、首次看到的时间)."""
    rows, total = await repo.javlibrary_wanted_list(limit=limit, offset=offset)
    base = _base_url(config)
    return WantedListResponse(
        items=[
            WantedItem(
                number=row.number,
                video_code=row.video_code,
                url=f"{base}/cn/?v={row.video_code}",
                first_seen_at=row.first_seen_at,
            )
            for row in rows
        ],
        total=total,
    )
