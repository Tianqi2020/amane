"""旧 NFO 导入的冲突审核: 列出判定记录, 人工选定取值."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Body, HTTPException, Query

from ...aggregate.reconcile import OrderRule
from ...config import NfoConfig
from ...db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus, SortOrder, TaskGroupKind
from ...db.repos import NfoReviewRow
from ...db.review_sort import NfoReviewSortField
from ...enums import MetadataField
from ...handlers.genre_canon import tag_target
from ...handlers.legacy_nfo import chosen_value, clean_chosen_tags, metadata_update
from ...handlers.models import CacheKind, OrganizePayload, ScrapePart, ScrapePayload
from ...handlers.review_retry import AdjudicatorUnavailable, ReviewRetryService
from ...parsing import ContentType
from ..deps import RepoDep, RuntimeDep
from ..models.nfo_reviews import (
    NfoReadjudicateRequest,
    NfoReadjudicateResponse,
    NfoRetryItem,
    NfoRetryRequest,
    NfoRetryResponse,
    NfoRetryStatus,
    NfoReviewItem,
    NfoReviewListResponse,
    NfoReviewResolveRequest,
    NfoReviewResolveResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/nfo-reviews", tags=["nfo-reviews"])


def _item(review: NfoFieldReview, number: str, title: str | None) -> NfoReviewItem:
    assert review.id is not None
    return NfoReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=number,
        title=title,
        field=review.field,
        status=review.status,
        choice=review.choice,
        nfo_value=review.nfo_value,
        online_value=review.online_value,
        evidence=review.evidence,
        confidence=review.confidence,
        reason=review.reason,
        updated_at=review.updated_at,
    )


def _row_item(row: NfoReviewRow) -> NfoReviewItem:
    return _item(row.review, row.number, row.title)


@router.get("")
async def list_nfo_reviews(
    repo: RepoDep,
    status: NfoReviewStatus | None = None,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: NfoReviewSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> NfoReviewListResponse:
    rows, total = await repo.list_nfo_reviews(
        status=status, metadata_id=metadata_id, offset=offset, limit=limit, sort=sort, order=order
    )
    return NfoReviewListResponse(items=[_row_item(row) for row in rows], total=total)


@router.post("/{review_id}/resolve")
async def resolve_nfo_review(
    review_id: int, req: NfoReviewResolveRequest, runtime: RuntimeDep
) -> NfoReviewResolveResponse:
    """写入选定值 (手动写入, 字段随之锁定) 并记为人工判定.

    已判定过的记录也可以改判. 所在库开启自动整理时为该条目的文件入队整理, 以重写 NFO.
    """
    repo = runtime.repo
    review = await repo.get_nfo_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="判定记录不存在")
    if req.choice is NfoReviewChoice.CUSTOM:
        assert req.value is not None
        value = req.value
    else:
        if review.nfo_value is None or review.online_value is None:
            raise HTTPException(status_code=409, detail="判定记录缺少候选值")
        try:
            value = chosen_value(req.choice, review.nfo_value, review.online_value)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        if review.field is MetadataField.TAGS:
            meta = await repo.get_metadata(review.metadata_id)
            if meta is not None:
                rule_sets = [runtime.config.hot.nfo.tags, NfoConfig().tags]
                value = clean_chosen_tags(review.field, value, rule_sets, meta.number)
    try:
        updates = metadata_update(review.field, value)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    # 取值与记录状态同一个写事务: 与手动重试串行, 不会在两步之间被改写.
    done = await repo.resolve_nfo_review(review_id, req.choice, updates)
    if done is None:
        raise HTTPException(status_code=404, detail="影片或判定记录不存在")
    metadata, resolved = done

    organize_ids: list[int] = []
    for media in await repo.get_media_by_metadata_id(review.metadata_id):
        library = await repo.get_library(media.library_id)
        if library is None or not library.auto_organize or media.id is None:
            continue
        for task, _reused in await repo.enqueue_organize(
            OrganizePayload(library_id=media.library_id, media_file_ids=[media.id])
        ):
            assert task.id is not None
            organize_ids.append(task.id)
    logger.info(
        "nfo review resolved",
        review_id=review_id,
        field=str(review.field),
        choice=str(req.choice),
        organize_tasks=organize_ids,
    )
    return NfoReviewResolveResponse(
        review=_item(resolved, metadata.number, metadata.title), organize_task_ids=organize_ids
    )


@router.post("/readjudicate")
async def readjudicate_nfo_reviews(
    req: Annotated[NfoReadjudicateRequest, Body(...)], repo: RepoDep
) -> NfoReadjudicateResponse:
    """把没经过大模型就转了人工的待审条目重新交给大模型裁决.

    挑出字段审核 / 身份审核里「未启用大模型或请求失败」的待审记录 (判定依据见 ``list_unadjudicated_files``),
    对其关联文件提交带旧 NFO 的刮削 (复用各站快照与译文缓存). 重刮时重新裁决, 字段审核整体替换、身份审核刷新或清除.
    大模型已给出结论 (含把握低) 的与人工处理过的不会被选中.
    """
    files = await repo.list_unadjudicated_files(library_id=req.library_id)
    numbers = list(dict.fromkeys(f.number for f in files))
    if req.dry_run or not files:
        return NfoReadjudicateResponse(matched=len(files), numbers=numbers)
    payloads = [
        ScrapePayload(
            number=f.number,
            content_type=f.content_type,
            media_file_id=f.media_id,
            use_cache={CacheKind.metadata, CacheKind.trans},
            legacy_nfo=True,
            no_organize=True,
            parts={ScrapePart.metadata, ScrapePart.images},  # (fork) 按快照重判文本并重选图片, 不为它请求来源站
        )
        for f in files
    ]
    group = await repo.create_task_group(
        TaskGroupKind.READJUDICATE, "", {"library_id": req.library_id, "matched": len(files)}
    )
    created = await repo.submit_scrape_tasks(payloads, group_id=group.id)
    task_ids = [task.id for task, _ in created if task.id is not None]
    overwritten = sum(1 for _, was in created if was)
    logger.info("nfo readjudicate submitted", matched=len(files), submitted=len(task_ids), overwritten=overwritten)
    return NfoReadjudicateResponse(
        matched=len(files), numbers=numbers, submitted=len(task_ids), overwritten=overwritten, task_ids=task_ids
    )


def _order_rule(runtime: RuntimeDep, content_type: ContentType) -> OrderRule:
    """该类型当前的来源顺序规则 (与刮削同口径)."""
    hot = runtime.config.hot
    return OrderRule(frozenset(hot.nfo_import.order_fields), tuple(hot.scraping.content_routes.get(content_type, ())))


def _retry_service(runtime: RuntimeDep) -> ReviewRetryService:
    if runtime.review_retry is None:
        runtime.review_retry = ReviewRetryService(
            runtime.repo,
            lambda: runtime.current_adjudicator(),
            lambda: runtime.config.hot.nfo_import.min_confidence,
            lambda field, value, number: runtime.translate_value(field, value, number),
            get_tag_rules=lambda: [runtime.config.hot.nfo.tags, NfoConfig().tags],
            get_order_rule=lambda content_type: _order_rule(runtime, content_type),
            get_tag_target=lambda: tag_target(runtime.config.hot),
            get_translator=lambda: runtime.hot_source.translator() if runtime.hot_source is not None else None,
        )
    return runtime.review_retry


@router.post("/retry")
async def retry_nfo_reviews(req: NfoRetryRequest, runtime: RuntimeDep) -> NfoRetryResponse:
    """把待审条目 (字段冲突与视频身份) 重新交给大模型判定一次, 不重刮.

    只处理仍待审的条目; 已在重试中的不重复提交. 一部片的字段冲突合成一次请求, 结果按刮削时同一套规则落库
    (把握度够才采用并改为大模型判定, 否则仍待审). 身份审核存的差异摘要能重建问题时直接重问; 不能时改为对该文件
    提交带旧 NFO 的刮削. 本次要问的不超过一部片 / 一个文件时同步执行并返回结果; 更多时放后台, 进度见
    ``GET /nfo-reviews/retry/status``. 大模型裁决未启用或不可用时返回 409.
    """
    service = _retry_service(runtime)
    try:
        submission = await service.submit(
            field_review_ids=req.field_review_ids,
            identity_review_ids=req.identity_review_ids,
            all_pending=req.all_pending,
            kind=req.kind,
        )
    except AdjudicatorUnavailable as e:
        raise HTTPException(status_code=409, detail="大模型裁决未启用或不可用, 请先在设置里启用并填好密钥") from e
    logger.info(
        "nfo review retry submitted",
        fields=submission.accepted_fields,
        identities=submission.accepted_identities,
        background=submission.background,
        in_flight=submission.skipped_in_flight,
    )
    return NfoRetryResponse(
        accepted_fields=submission.accepted_fields,
        accepted_identities=submission.accepted_identities,
        skipped_not_pending=submission.skipped_not_pending,
        skipped_in_flight=submission.skipped_in_flight,
        background=submission.background,
        items=[NfoRetryItem(kind=r.kind, id=r.id, outcome=r.outcome) for r in submission.results],
        rescrape_task_ids=submission.rescrape_task_ids,
        organize_task_ids=submission.organize_task_ids,
    )


def _retry_status(service: ReviewRetryService) -> NfoRetryStatus:
    p = service.progress
    return NfoRetryStatus(
        running=p.running,
        total=p.total,
        done=p.done,
        decided=p.decided,
        pending=p.pending,
        rescrape=p.rescrape,
        skipped=p.skipped,
        failed=p.failed,
        organize_queued=p.organize_queued,
        busy_field_review_ids=service.busy_field_ids,
        busy_identity_review_ids=service.busy_identity_ids,
    )


@router.get("/retry/status")
async def nfo_retry_status(runtime: RuntimeDep) -> NfoRetryStatus:
    """后台重试的进度 (按条目计数, 累计到全部做完; 之后再提交时清零), 与仍在重试中的条目 id."""
    return _retry_status(_retry_service(runtime))


@router.post("/retry/cancel")
async def cancel_nfo_retry(runtime: RuntimeDep) -> NfoRetryStatus:
    """停止后台重试: 已完成的保留, 没做完的不再继续. 没有批量在跑时无操作."""
    service = _retry_service(runtime)
    await service.cancel()
    return _retry_status(service)
