"""冲突审核「重审」: 按现行规则把已有待审行重新判一遍. 先预估 (只读), 用户确认后才执行; 执行记日志, 可撤销."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import TaskType
from ...db.repo_types import UndoConflictError
from ...db.repos import RejudgeLogNotFound, RejudgeUndoConflict
from ...db.review_rejudge_models import ReviewRejudgeLog
from ...handlers.models import ReviewRejudgePayload
from ...reviews.rejudge import service
from ...reviews.rejudge.protocol import RejudgeKind, RejudgeScope
from ...reviews.rejudge.registry import build_rejudger, implemented_kinds
from ..deps import ConfigDep, RepoDep
from ..models.review_rejudge import (
    RejudgeLogItem,
    RejudgeLogListResponse,
    RejudgePreviewItem,
    RejudgeRequest,
    RejudgeResponse,
    RejudgeSampleItem,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/reviews", tags=["review-rejudge"])


def _preview_item(p: service.RejudgePreview) -> RejudgePreviewItem:
    return RejudgePreviewItem(
        kind=p.kind,
        total=p.total,
        counts=p.counts,
        samples={
            outcome: [RejudgeSampleItem(id=s.row_id, subject=s.subject, reason=s.reason, detail=s.detail) for s in rows]
            for outcome, rows in p.samples.items()
        },
        reasons=p.reasons,
        token=p.token,
    )


def _log_item(entry: ReviewRejudgeLog) -> RejudgeLogItem:
    assert entry.id is not None
    return RejudgeLogItem(
        id=entry.id,
        task_id=entry.task_id,
        kind=entry.kind,
        row_table=entry.row_table,
        row_id=entry.row_id,
        outcome=entry.outcome,
        reason=entry.reason,
        before=entry.before,
        after=entry.after,
        follow_ups=entry.follow_ups,
        created_at=entry.created_at,
        undone_at=entry.undone_at,
        undo_note=entry.undo_note,
    )


@router.get("/rejudge-log")
async def list_rejudge_log(
    repo: RepoDep,
    kind: str | None = None,
    task_id: int | None = None,
    row_id: int | None = None,
    include_undone: bool = True,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> RejudgeLogListResponse:
    """重审日志 (新的在前): 每条是一次对审核行的改动, 带改动前后的列值."""
    rows, total = await repo.list_rejudge_log(
        kind=kind, task_id=task_id, row_id=row_id, include_undone=include_undone, offset=offset, limit=limit
    )
    return RejudgeLogListResponse(items=[_log_item(r) for r in rows], total=total)


@router.post("/rejudge-log/{log_id}/undo")
async def undo_rejudge_log(log_id: int, repo: RepoDep) -> RejudgeLogItem:
    """撤销一条重审改动: 撤回 / 改写按改动前的列值还原 (审核行在重审之后又被改过则 409); 自动合并按分类重名的撤销合并走."""
    entry = await repo.get_rejudge_log(log_id)
    if entry is None:
        raise HTTPException(404, detail="重审日志不存在")
    if entry.undone_at is not None:
        raise HTTPException(409, detail="这条重审改动已经撤销")
    try:
        if any(f.get("undo") == "facet_group" for f in entry.follow_ups):
            try:
                undone = await repo.undo_facet_group(entry.row_id)
            except UndoConflictError as exc:
                raise HTTPException(409, detail=str(exc)) from exc
            if undone is None:
                raise HTTPException(404, detail="审核行已不存在")
            entry = await repo.mark_rejudge_undone(log_id, "已撤销合并")
        elif any(f.get("undo") == "nfo_value" for f in entry.follow_ups):
            entry = await repo.undo_nfo_value_rejudge(log_id)
        else:
            entry = await repo.undo_rejudge_columns(log_id)
    except RejudgeLogNotFound as exc:
        raise HTTPException(404, detail="重审日志不存在") from exc
    except RejudgeUndoConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return _log_item(entry)


@router.post("/{kind}/rejudge")
async def rejudge_reviews(kind: RejudgeKind, req: RejudgeRequest, repo: RepoDep, config: ConfigDep) -> RejudgeResponse:
    """重审一类审核: ``dry_run`` (默认) 只返回预估 (各结果计数、每种至多 20 条样例、摘要 ``token``), 不写库.

    真执行须 ``dry_run=false``、``confirm=true`` 并带预估的 ``token``: 摘要与现状不一致 (预估后审核行又变了) 返回 409,
    一致则建 ``REVIEW_REJUDGE`` 任务 (逐行重判再落库, 写锁内核对行版本). 不联网、不调大模型、不碰整理;
    离线判不了的行不动, 计入「需重刮」「需大模型」.
    """
    if kind not in implemented_kinds():
        raise HTTPException(501, detail=f"类别 {kind.value} 的重审尚未实现")
    rejudger = build_rejudger(kind, repo, config.hot)
    assert rejudger is not None
    scope = RejudgeScope(ids=req.ids)
    if req.dry_run:
        return RejudgeResponse(preview=_preview_item(await service.preview(rejudger, scope)))
    if not req.confirm or not req.token:
        raise HTTPException(422, detail="执行重审须 confirm=true 并带上预估返回的 token")
    verdicts = await service.judge_scope(rejudger, scope)
    if service.preview_token(verdicts) != req.token:
        raise HTTPException(409, detail="预估已过期: 审核行在预估之后又变了, 请重新预估")
    payload = ReviewRejudgePayload(
        kind=kind, ids=req.ids, token=req.token, rescrape_needed=req.rescrape_needed, sync_nfo=req.sync_nfo
    )
    task = await repo.create_task(TaskType.REVIEW_REJUDGE, payload)
    return RejudgeResponse(preview=_preview_item(service.build_preview(kind, verdicts)), task_id=task.id)
