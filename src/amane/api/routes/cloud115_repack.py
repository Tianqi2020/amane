"""115 原版核实与后台重新打包 (fork): 状态与开关、原档清单、问题的处理、试传."""

from __future__ import annotations

import csv
import io
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from ...cloud115.classify import match_key
from ...cloud115.repack.originals import Cloud115Packing
from ...cloud115.repack.pipeline import ACCEPTABLE, batch_of
from ...cloud115.repack.records import contents_of, sources_of
from ...cloud115.repack.service import RepackService
from ...cloud115.stops import Cloud115PauseReason, NotReady
from ...db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus, Cloud115OriginalStep
from ...db.cloud115_sort import Cloud115OriginalSortField
from ...db.models import SortOrder, TaskType
from ...db.repos.cloud115_originals import OriginalQuery
from ...handlers import Cloud115ApplyPayload
from ...operator_context import current_approval
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.cloud115 import Cloud115TaskSubmitted
from ..models.cloud115_repack import (
    Cloud115CheckStep,
    Cloud115KeyHoldConfirm,
    Cloud115KeyHoldItem,
    Cloud115KeyHoldList,
    Cloud115OriginalDetail,
    Cloud115OriginalIgnore,
    Cloud115OriginalItem,
    Cloud115OriginalNumber,
    Cloud115OriginalPage,
    Cloud115OriginalRetry,
    Cloud115OriginalsChanged,
    Cloud115RepackBlocker,
    Cloud115RepackStart,
    Cloud115RepackStatus,
    Cloud115TransferCheck,
)
from ..support.seen import digest, require_seen
from ..ui_session import request_operator  # (fork)
from .cloud115 import require_idle, submit

if TYPE_CHECKING:
    from ...cloud115.repack.service import CheckProgress
    from ...db.cloud115_models import Cloud115Original

logger = structlog.get_logger()

router = APIRouter(prefix="/cloud115/repack", tags=["cloud115"])

_GB = 1024**3
_CONFIRM_BUTTON = "界面按钮「确认删除旧文件」"
_CSV_PAGE = 2000


def _service(runtime: RuntimeDep) -> RepackService:
    if runtime.cloud115_repack is None:
        raise HTTPException(status_code=503, detail="后台重新打包没有启动")
    return runtime.cloud115_repack


ServiceDep = Annotated[RepackService, Depends(_service)]


def _item(row: Cloud115Original) -> Cloud115OriginalItem:
    assert row.id is not None
    sources = sources_of(row)
    problem = Cloud115OriginalProblem(row.problem) if row.problem is not None else None
    return Cloud115OriginalItem(
        id=row.id,
        number=row.number,
        number_picked=row.number_picked,
        cd=row.cd,
        version=row.version_folder,
        packing=Cloud115Packing(row.packing),
        status=Cloud115OriginalStatus(row.status),
        step=Cloud115OriginalStep(row.step),
        problem=problem,
        detail=row.detail,
        folder=str(PurePosixPath(row.origin).parent),
        path=row.path,
        size=row.size,
        volumes=len(sources),
        old_sha1=sources[0].sha1 if sources else None,
        duration_s=row.duration_s,
        duration_checked=row.duration_checked,
        width=row.width,
        height=row.height,
        frame_rate=row.frame_rate,
        codec=row.codec,
        pack_name=row.pack_name,
        pack_size=row.pack_size,
        pack_sha1=row.pack_sha1,
        key_id=row.key_id,
        uploaded_at=row.uploaded_at,
        updated_at=row.updated_at,
        can_accept=problem in ACCEPTABLE,
        can_undo=row.status in (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED),
    )


def _check(progress: CheckProgress | None) -> Cloud115TransferCheck | None:
    if progress is None:
        return None
    return Cloud115TransferCheck(
        running=progress.running,
        started_at=progress.started_at,
        steps=[Cloud115CheckStep(name=step.name, ok=step.ok, detail=step.detail) for step in progress.steps],
        error=progress.error,
    )


async def _require(repo: RepoDep, original_id: int) -> Cloud115Original:
    row = await repo.cloud115_original(original_id)
    if row is None:
        raise HTTPException(status_code=404, detail="核实表里没有这一份 (可能已经随盘点更新掉了)")
    return row


@router.get("/status")
async def cloud115_repack_status(repo: RepoDep, config: ConfigDep, service: ServiceDep) -> Cloud115RepackStatus:
    state, totals = await repo.cloud115_repack_state(), await repo.cloud115_original_totals()
    blocker: Cloud115RepackBlocker | None = None
    if not state.running:
        try:
            await service.check_ready()
        except NotReady as exc:
            blocker = Cloud115RepackBlocker(reason=exc.reason, text=str(exc))
    return Cloud115RepackStatus(
        running=state.running,
        phase=service.live.phase,
        trial_left=state.trial_left,
        stopped=Cloud115PauseReason(state.stopped) if state.stopped is not None else None,
        error=state.error,
        blocker=blocker,
        download_rate=service.live.download_rate,
        upload_rate=service.live.upload_rate,
        uploaded_24h=await service.uploaded_today(),
        daily_limit=config.hot.cloud115.repack_daily_gb * _GB,
        counts=totals.counts,
        sizes=totals.sizes,
        problems=await repo.cloud115_original_problems(),
        problems_seen={  # (fork)
            problem: digest(await repo.cloud115_problem_original_ids(problem))
            for problem in await repo.cloud115_original_problems()
        },
        check=_check(service.check),
    )


@router.post("/start", status_code=204)
async def cloud115_repack_start(req: Cloud115RepackStart, repo: RepoDep, service: ServiceDep) -> None:
    """开始或继续后台重新打包. ``trial`` 只做几份, 做完停下等用户看."""
    if await repo.cloud115_latest_scan(finished=True) is None:
        raise HTTPException(status_code=409, detail="盘点还没做完: 先把盘点做完, 才知道有哪些原档")
    try:
        await service.begin(trial=req.trial)
    except NotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/pause", status_code=204)
async def cloud115_repack_pause(service: ServiceDep) -> None:
    """停下; 做了一半的留着, 下次接着做."""
    await service.pause()


@router.post("/abort", status_code=204)
async def cloud115_repack_abort(service: ServiceDep) -> None:
    """停下并删掉本机的临时文件; 做了一半的从头来. 115 上的旧文件都没动过."""
    await service.abort()


@router.post("/check", status_code=202)
async def cloud115_repack_check(repo: RepoDep, config: ConfigDep, service: ServiceDep) -> Cloud115TransferCheck:
    """用程序自己生成的小文件在 115 上试传、测速, 结束后删进回收站. 进度见状态接口的 ``check``."""
    await require_idle(repo, config)
    try:
        progress = _check(await service.start_check())
    except NotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    assert progress is not None
    return progress


StatusQuery = Annotated[Cloud115OriginalStatus | None, Query()]
ProblemQuery = Annotated[Cloud115OriginalProblem | None, Query()]
TextQuery = Annotated[str, Query(max_length=200, description="番号或位置里含有")]


@router.get("/originals")
async def cloud115_repack_originals(
    repo: RepoDep,
    status: StatusQuery = None,
    problem: ProblemQuery = None,
    text: TextQuery = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115OriginalSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115OriginalPage:
    query = OriginalQuery(status=status, problem=problem, text=text)
    rows, total = await repo.cloud115_query_originals(query, offset=offset, limit=limit, sort=sort, order=order)
    return Cloud115OriginalPage(items=[_item(row) for row in rows], total=total)


def _cell(value: object) -> str:
    """表格软件会把 ``=``、``+``、``-``、``@`` 开头的当公式算: 前面加一个单引号."""
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/originals.csv", response_class=Response)
async def cloud115_repack_originals_csv(
    repo: RepoDep, status: StatusQuery = None, problem: ProblemQuery = None, text: TextQuery = ""
) -> Response:
    """按同样的筛选导出整张表."""
    query, fields = OriginalQuery(status=status, problem=problem, text=text), list(Cloud115OriginalItem.model_fields)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(fields)
    offset = 0
    while True:
        rows, total = await repo.cloud115_query_originals(query, offset=offset, limit=_CSV_PAGE)
        writer.writerows([_cell(value) for value in _item(row).model_dump(mode="json").values()] for row in rows)
        offset += len(rows)
        if not rows or offset >= total:
            break
    headers = {"Content-Disposition": 'attachment; filename="cloud115-originals.csv"', "Cache-Control": "no-store"}
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)


@router.get("/originals/{original_id}")
async def cloud115_repack_original(original_id: int, repo: RepoDep) -> Cloud115OriginalDetail:
    row = await _require(repo, original_id)
    return Cloud115OriginalDetail(**_item(row).model_dump(), contents=contents_of(row))


@router.post("/originals/retry")
async def cloud115_repack_retry(
    req: Cloud115OriginalRetry, repo: RepoDep, service: ServiceDep
) -> Cloud115OriginalsChanged:
    """有问题的、不再管的放回去再做; ``accept`` 时这个问题不再拦."""
    ids = req.ids
    if req.problem is not None:  # (fork) 只处理看到的那一批
        ids = await repo.cloud115_problem_original_ids(req.problem)
        require_seen(req.seen, ids)
    changed = await repo.cloud115_retry_originals(ids, acceptable=ACCEPTABLE if req.accept else ())
    service.touch()
    return Cloud115OriginalsChanged(changed=changed)


@router.post("/originals/ignore")
async def cloud115_repack_ignore(req: Cloud115OriginalIgnore, repo: RepoDep) -> Cloud115OriginalsChanged:
    """不再管: 115 上的旧文件原样留着."""
    return Cloud115OriginalsChanged(changed=await repo.cloud115_ignore_originals(req.ids))


@router.put("/originals/{original_id}/number")
async def cloud115_repack_number(
    original_id: int, req: Cloud115OriginalNumber, repo: RepoDep, service: ServiceDep
) -> Cloud115OriginalItem:
    """手动填番号再试. 和「文件」页的手动认领是同一处."""
    row = await _require(repo, original_id)
    if not match_key(req.number):
        raise HTTPException(status_code=422, detail="番号不能只有符号")
    if row.status not in (Cloud115OriginalStatus.PENDING, Cloud115OriginalStatus.PROBLEM):
        raise HTTPException(status_code=409, detail="正在做或已经做完的不能改番号")
    if await repo.cloud115_annotate(row.source_id, manual_number=req.number) is None:
        raise HTTPException(status_code=404, detail="索引里没有这个文件 (重新盘点后再试)")
    await service.refresh()
    await repo.cloud115_retry_originals([original_id])
    service.touch()
    return _item(await _require(repo, original_id))


@router.post("/originals/{original_id}/undo", status_code=202)
async def cloud115_repack_undo(original_id: int, repo: RepoDep, config: ConfigDep) -> Cloud115TaskSubmitted:
    """撤销换包: 旧文件从 115 回收站还原, 新包移回暂存文件夹. 以后不会自己再换, 除非点重试."""
    row = await _require(repo, original_id)
    batch = batch_of(original_id)
    if row.status not in (
        Cloud115OriginalStatus.VERIFIED,
        Cloud115OriginalStatus.PACKED,
    ) or not await repo.cloud115_ops(batch):
        raise HTTPException(status_code=409, detail="这一份还没换过, 没有可撤销的")
    return await submit(repo, config, TaskType.CLOUD115_APPLY, Cloud115ApplyPayload(undo_batch=batch))


@router.get("/holds")
async def cloud115_repack_key_holds(repo: RepoDep) -> Cloud115KeyHoldList:
    """待确认清单: 新包的钥匙没导出过, 留着没删的旧文件. 导出钥匙后这些自己从清单里消失."""
    items = []
    for hold, step in await repo.cloud115_key_holds():
        items.append(
            Cloud115KeyHoldItem(
                file_id=hold.file_id,
                number=hold.number,
                name=hold.name,
                path=hold.path,
                size=hold.size,
                key_id=hold.key_id,
                held_at=hold.held_at,
                background=step == Cloud115OriginalStep.PLACED,
            )
        )
    return Cloud115KeyHoldList(items=items)


@router.post("/holds/confirm")
async def cloud115_repack_confirm_holds(
    req: Cloud115KeyHoldConfirm, request: Request, repo: RepoDep, service: ServiceDep
) -> Cloud115OriginalsChanged:
    """确认不导出钥匙也删这些旧文件 (进 115 回收站). 记下谁、何时、按的按钮或同意原话."""
    changed = await repo.cloud115_confirm_holds(
        [(ref.file_id, ref.key_id) for ref in req.holds],
        by=request_operator(request),
        statement=current_approval() or _CONFIRM_BUTTON,
    )
    service.touch()
    return Cloud115OriginalsChanged(changed=changed)
