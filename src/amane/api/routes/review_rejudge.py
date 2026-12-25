"""冲突审核「重审」: 按现行规则把已有待审行重新判一遍. 先预估 (只读), 用户确认后才执行; 执行记日志, 可撤销."""

from dataclasses import replace
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...db.models import TaskType
from ...db.repo_types import UndoConflictError
from ...db.repos import RejudgeLogNotFound, RejudgeUndoConflict
from ...db.review_rejudge_models import ReviewRejudgeLog
from ...enum_text import enum_text  # (fork)
from ...handlers.models import ReviewRejudgePayload
from ...handlers.nfo_field_sync import reverse_sync_payloads
from ...reviews.rejudge import service
from ...reviews.rejudge.protocol import RejudgeKind, RejudgeScope
from ...reviews.rejudge.registry import build_rejudger, implemented_kinds
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.review_rejudge import (
    RejudgeBatchUndoResponse,
    RejudgeFilmUndoResponse,
    RejudgeLogItem,
    RejudgeLogListResponse,
    RejudgePreviewItem,
    RejudgeRequest,
    RejudgeResponse,
    RejudgeSampleItem,
    RejudgeUndoFailure,
)
from ..support.facet_sync import submit_nfo_sync
from ..support.task_resolve import MANAGEMENT_TASK_PRIORITY

logger = structlog.get_logger()

router = APIRouter(prefix="/reviews", tags=["review-rejudge"])

ASYNC_PREVIEW_ROWS = 100
"""待审行超过这个数, 预估改在任务里做 (同步预估要逐行判定, 行多了请求会等很久)."""


def _preview_item(p: service.RejudgePreview) -> RejudgePreviewItem:
    return RejudgePreviewItem(
        preview_id=p.preview_id,
        kind=p.kind,
        total=p.total,
        counts=p.counts,
        samples={
            outcome: [RejudgeSampleItem(id=s.row_id, subject=s.subject, reason=s.reason, detail=s.detail) for s in rows]
            for outcome, rows in p.samples.items()
        },
        reasons=p.reasons,
        rescrape_films=p.rescrape_films,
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


async def _undo_entry(repo: RepoDep, config: ConfigDep, entry: ReviewRejudgeLog) -> ReviewRejudgeLog:
    """撤销一条日志; 失败抛 ``HTTPException`` (404 / 409), 什么都不写."""
    assert entry.id is not None
    try:
        if any(f.get("undo") == "facet_group" for f in entry.follow_ups):
            try:
                # 合并撤销、审核行回到待审、连带撤回的日志、本条盖章: 同一个写事务.
                undone = await repo.undo_facet_group(entry.row_id, rejudge_log_id=entry.id)
            except UndoConflictError as exc:
                raise HTTPException(409, detail=str(exc)) from exc
            if undone is None:
                raise HTTPException(404, detail="审核行已不存在")
            # (fork) 合并过的名字可能已写进 NFO (当时同步过, 或之后整理写的), 撤销一并改回.
            await submit_nfo_sync(repo, config, reverse_sync_payloads(undone.review.kind, undone.restored))
            refreshed = await repo.get_rejudge_log(entry.id)
            assert refreshed is not None
            return refreshed
        if any(f.get("undo") == "image_cover_order" for f in entry.follow_ups):
            return await repo.undo_image_cover_order(entry.id)
        if any(f.get("undo") == "nfo_value" for f in entry.follow_ups):
            return await repo.undo_nfo_value_rejudge(entry.id)
        if any(f.get("undo") == "unmask_value" for f in entry.follow_ups):
            return await repo.undo_unmask_rejudge(entry.id)
        if any(f.get("undo") == "actor_corrections" for f in entry.follow_ups):
            return await repo.undo_actor_field_rejudge(entry.id)
        return await repo.undo_rejudge_columns(entry.id)
    except RejudgeLogNotFound as exc:
        raise HTTPException(404, detail="重审日志不存在") from exc
    except RejudgeUndoConflict as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.post("/rejudge-log/undo")
async def undo_rejudge_task(
    task_id: Annotated[int, Query(ge=1)], repo: RepoDep, config: ConfigDep
) -> RejudgeBatchUndoResponse:
    """按任务整批撤销: 这次重审任务留下的、还没撤销的日志从新到旧逐条撤销; 单条撤不了 (行之后又被改过) 的跳过并列出原因."""
    logs: list[ReviewRejudgeLog] = []
    offset = 0
    while True:
        rows, total = await repo.list_rejudge_log(task_id=task_id, include_undone=False, offset=offset, limit=200)
        logs.extend(rows)
        offset += len(rows)
        if not rows or offset >= total:
            break
    undone = 0
    failed: list[RejudgeUndoFailure] = []
    for entry in sorted(logs, key=lambda e: e.id or 0, reverse=True):
        assert entry.id is not None
        current = await repo.get_rejudge_log(entry.id)
        if current is None or current.undone_at is not None:
            continue  # 前面的撤销已连带处理 (合并连带的撤回日志)
        try:
            await _undo_entry(repo, config, current)
            undone += 1
        except HTTPException as exc:
            failed.append(RejudgeUndoFailure(log_id=entry.id, reason=str(exc.detail)))
    return RejudgeBatchUndoResponse(task_id=task_id, undone=undone, failed=failed)


@router.post("/rejudge-log/undo-image-film")
async def undo_image_rejudge_film(
    metadata_id: Annotated[int, Query(ge=1)], repo: RepoDep, config: ConfigDep
) -> RejudgeFilmUndoResponse:
    """按影片整组撤销封面重审: 这部片各封面审核行还没撤销的重审日志从新到旧逐条撤销 (封面顺序与各行一起还原, 一组一次);
    单条撤不了 (行或顺序之后又被改过) 的跳过并列出原因."""
    rows, _ = await repo.page_image_reviews(metadata_id=metadata_id, status=None, offset=0, limit=200)
    logs: list[ReviewRejudgeLog] = []
    for item in rows:
        if item.review.id is not None:
            found, _ = await repo.list_rejudge_log(kind="image", row_id=item.review.id, include_undone=False, limit=200)
            logs.extend(found)
    undone = 0
    failed: list[RejudgeUndoFailure] = []
    for entry in sorted(logs, key=lambda e: e.id or 0, reverse=True):
        assert entry.id is not None
        try:
            await _undo_entry(repo, config, entry)
            undone += 1
        except HTTPException as exc:
            failed.append(RejudgeUndoFailure(log_id=entry.id, reason=str(exc.detail)))
    return RejudgeFilmUndoResponse(metadata_id=metadata_id, undone=undone, failed=failed)


@router.post("/rejudge-log/{log_id}/undo")
async def undo_rejudge_log(log_id: int, repo: RepoDep, config: ConfigDep) -> RejudgeLogItem:
    """撤销一条重审改动: 撤回 / 改写按改动前的列值还原 (审核行在重审之后又被改过则 409); 自动合并走分类重名的撤销合并, 行回到待审."""
    entry = await repo.get_rejudge_log(log_id)
    if entry is None:
        raise HTTPException(404, detail="重审日志不存在")
    if entry.undone_at is not None:
        raise HTTPException(409, detail="这条重审改动已经撤销")
    return _log_item(await _undo_entry(repo, config, entry))


@router.post("/{kind}/rejudge")
async def rejudge_reviews(
    kind: RejudgeKind, req: RejudgeRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> RejudgeResponse:
    """重审一类审核: ``dry_run`` (默认) 只返回预估 (各结果计数、每种至多 20 条样例、摘要 ``token``), 不写库.

    真执行须 ``dry_run=false``、``confirm=true`` 并带预估的 ``token``: 摘要与现状不一致 (预估后审核行又变了) 返回 409,
    一致则建 ``REVIEW_REJUDGE`` 任务 (逐行重判再落库, 写锁内核对行版本). 不联网、不调大模型、不碰整理;
    离线判不了的行不动, 计入「需重刮」「需大模型」.
    """
    if kind not in implemented_kinds():
        raise HTTPException(501, detail=f"「{enum_text(kind)}」这一类还不能重审")
    rejudger = build_rejudger(kind, repo, config.hot, runtime.resource_store)
    assert rejudger is not None
    scope = RejudgeScope(ids=req.ids, metadata_ids=req.metadata_ids)
    frozen = config.hot.reviews.rejudge_frozen_scope  # (fork) 冻结预估范围, 设置 reviews.rejudge_frozen_scope
    if req.dry_run:
        rows = len(await rejudger.digest(scope))
        if rows > ASYNC_PREVIEW_ROWS:  # (fork) 行多的预估放进任务, 不占着请求等
            task = await repo.create_task(
                TaskType.REVIEW_REJUDGE,
                ReviewRejudgePayload(
                    kind=kind, ids=req.ids, metadata_ids=req.metadata_ids, dry_run=True, all_samples=req.all_samples
                ),
                MANAGEMENT_TASK_PRIORITY,  # (fork) 用户手动发起的管理类任务比刮削高一级 (Q224)
            )
            return RejudgeResponse(preview_task_id=task.id)
        done = await service.preview(rejudger, scope, all_samples=req.all_samples)
        if frozen:  # (fork) 冻结这次预估判过的行
            done = replace(
                done,
                preview_id=await repo.save_rejudge_preview(
                    kind.value, {"ids": req.ids, "metadata_ids": req.metadata_ids}, done.frozen_rows
                ),
            )
        return RejudgeResponse(preview=_preview_item(done))
    if frozen and req.preview_id is not None:  # (fork) 冻结范围: 只核对预估是否还在, 行的变化在任务里逐行处理
        if not req.confirm:
            raise HTTPException(422, detail="执行重审须 confirm=true")
        saved = await repo.get_rejudge_preview(req.preview_id)
        if saved is None or saved.kind != kind.value:
            raise HTTPException(409, detail="预估已过期或不存在, 请重新预估")
        task = await repo.create_task(
            TaskType.REVIEW_REJUDGE,
            ReviewRejudgePayload(
                kind=kind,
                ids=req.ids,
                metadata_ids=req.metadata_ids,
                preview_id=req.preview_id,
                rescrape_needed=req.rescrape_needed,
                sync_nfo=req.sync_nfo,
            ),
            MANAGEMENT_TASK_PRIORITY,  # (fork) Q224
        )
        return RejudgeResponse(task_id=task.id)
    if not req.confirm or not req.token:
        raise HTTPException(422, detail="执行重审须 confirm=true 并带上预估返回的 token")
    # 只核对待审行摘要 (id + 行版本), 不在请求里整批重判; 判定只在任务里做 (任务里再按组核对判定摘要).
    digest, _parts = service.split_token(req.token)
    if service.digest_token(await rejudger.digest(scope)) != digest:
        raise HTTPException(409, detail="预估已过期: 审核行在预估之后又变了, 请重新预估")
    payload = ReviewRejudgePayload(
        kind=kind,
        ids=req.ids,
        metadata_ids=req.metadata_ids,
        token=req.token,
        rescrape_needed=req.rescrape_needed,
        sync_nfo=req.sync_nfo,
    )
    task = await repo.create_task(TaskType.REVIEW_REJUDGE, payload, MANAGEMENT_TASK_PRIORITY)  # (fork) Q224
    return RejudgeResponse(task_id=task.id)
