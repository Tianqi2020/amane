"""身份审核: 列出旧 NFO 与网上差别很大、没能确认视频是不是刮到的这部片而被搁置整理的文件, 人工确认."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from ... import failures  # (fork)
from ...db.models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    Metadata,
    SortOrder,
    TaskType,
)
from ...db.repos import IdentityAlreadyResolved, IdentityNotRejudgeable, IdentityReviewRow
from ...db.repository import Repository
from ...db.review_sort import IdentityReviewSortField
from ...enum_text import enum_text  # (fork)
from ...handlers.duration_review import enqueue_organize_for_files
from ...handlers.models import OrganizePayload, ScrapePayload
from ...lineage import runtime as lineage_runtime
from ...operator_context import (  # (fork)
    API,
    current_operator,
    refuse_unattended_organize,  # (fork)
)
from ..deps import RepoDep
from ..models.identity_reviews import (
    IdentityAction,
    IdentityDifference,
    IdentityDurationGap,
    IdentityMgsEdition,
    IdentityResolveRequest,
    IdentityResolveResponse,
    IdentityReviewItem,
    IdentityReviewListResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/identity-reviews", tags=["identity-reviews"])


def _item(review: IdentityReview, *, number: str, title: str | None, path: str) -> IdentityReviewItem:
    assert review.id is not None
    return IdentityReviewItem(
        id=review.id,
        media_file_id=review.media_file_id,
        metadata_id=review.metadata_id,
        kind=review.kind,
        number=number,
        title=title,
        path=path,
        status=review.status,
        resolution=review.resolution,
        verdict=review.verdict,
        confidence=review.confidence,
        reason=_reason(review),
        file_duration=review.file_duration,
        difference_reasons=list(review.difference_reasons),
        differences=_differences(review),
        duration_gap=_duration_gap(review),
        mgs_edition=_mgs_edition(review),
        updated_at=review.updated_at,
    )


def _differences(review: IdentityReview) -> list[IdentityDifference]:
    """(fork) 认不出的差异行只跳过这一行并记日志, 不让整页列表读不出."""
    out: list[IdentityDifference] = []
    for item in review.differences:
        if item.get("context"):
            continue
        try:
            out.append(IdentityDifference.model_validate(item))
        except ValidationError:
            logger.warning("bad difference row ignored", review_id=review.id, field=item.get("field"))
    return out


def _reason(review: IdentityReview) -> str:
    """(fork) 片长不符的理由后面写清文件与各来源的分钟数."""
    note = next((d.get("text") for d in review.differences if d.get("context") == "site_runtimes"), None)
    return f"{review.reason} ({note})" if note else review.reason


def _duration_gap(review: IdentityReview) -> IdentityDurationGap | None:
    if review.kind is not IdentityReviewKind.DURATION:
        return None
    for item in review.differences:
        if item.get("context") == "duration_gap":
            try:
                return IdentityDurationGap.model_validate(item)
            except ValidationError:
                logger.warning("bad duration_gap detail ignored", review_id=review.id, exc_info=True)
                return None
    return None


def _mgs_edition(review: IdentityReview) -> IdentityMgsEdition | None:
    if review.kind is not IdentityReviewKind.DURATION:
        return None
    for item in review.differences:
        if item.get("context") == "mgs_edition":
            try:
                return IdentityMgsEdition.model_validate(item)
            except ValidationError:
                logger.warning("bad mgs_edition detail ignored", review_id=review.id, exc_info=True)
                return None
    return None


def _row_item(row: IdentityReviewRow) -> IdentityReviewItem:
    return _item(row.review, number=row.number, title=row.title, path=row.path)


@router.get("")
async def list_identity_reviews(
    repo: RepoDep,
    status: IdentityReviewStatus | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: IdentityReviewSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> IdentityReviewListResponse:
    rows, total = await repo.list_identity_reviews(status=status, offset=offset, limit=limit, sort=sort, order=order)
    return IdentityReviewListResponse(items=[_row_item(row) for row in rows], total=total)


def _decided_by() -> str:
    """(fork) 第二层记谁点的: 服务端按请求头判定."""
    return current_operator() or API


async def _after_click(
    repo: Repository,
    review: IdentityReview,
    metadata: Metadata,
    decision: str,
    *,
    released: list[str],
    note: str,
    decided_by: str,
) -> list[int]:
    """用户点了「是网上那部」「是旧 NFO 那部」「撤销」之后: 把选择记进第二层 (用户的选择以那条记录为准),
    再排一次缓存重刮 (只刮削: 不落盘、不整理, 只用库里已有的快照与翻译缓存, 不联网重新取) 让新的判定立刻生效.
    第二层写失败只记 error, 不挡点击; 返回排出的重刮任务 id."""
    await _record_decision(review, metadata, decision, released=released, note=note, decided_by=decided_by)
    if review.kind is not IdentityReviewKind.NFO:
        return []
    payload = ScrapePayload(
        number=metadata.number,
        content_type=metadata.content_type,
        variant=metadata.variant,
        media_file_id=review.media_file_id,
        no_organize=True,
    )
    task = await repo.create_task(TaskType.SCRAPE, payload)
    return [task.id] if task.id is not None else []


async def _record_decision(
    review: IdentityReview, metadata: Metadata, decision: str, *, released: list[str], note: str, decided_by: str
) -> None:
    """把用户在身份待审上的选择 (连同说明) 记进第二层 (``decided_by`` 记谁点的); 写失败只记 error, 不挡点击."""
    store = lineage_runtime.get_store()
    if store is not None:
        try:
            with failures.watch(  # (fork) 没有自动重试, 第一次就告警
                "lineage_decision",
                "人工裁决没记进第二层历史",
                threshold=1,
                hint="不会自动补记: 这次裁决已生效, 只是历史里缺这一条; 原因见日志",
            ):
                await store.record_user_decision(
                    metadata.number,
                    metadata.variant or "",
                    metadata_id=metadata.id,
                    decision=decision,
                    released_sites=released,
                    review_id=review.id,
                    note=note,
                    decided_by=decided_by,
                )
        except Exception:
            logger.error("lineage user decision record failed", review_id=review.id, exc_info=True)


@router.post("/{review_id}/resolve")
async def resolve_identity_review(
    review_id: int, req: IdentityResolveRequest, repo: RepoDep
) -> IdentityResolveResponse:
    """处理一条身份待审; 三个动作各管各的 (只有「只放行整理」会在库开了自动整理时补排整理; 「是网上那部」「是旧 NFO 那部」只回答「这是哪部片」, 不排整理, 返回 ``organize_ready`` 提示可以去整理).

    - ``same`` 只放行整理: 不改变身份判定, 不动站点快照.
    - ``nfo`` 是旧 NFO 那部: (fork, 2026-12-19) 界面已不再提供 —— 旧 NFO 不是可信来源, 身份判断不再看它; 接口仍接受, 只记录这次选择 (不再排除任何站), 以前选过的记录仍可撤销.
    - ``online`` 是网上那部: 扣着 / 被排除的站放行当支持方 (按站记内容指纹), 清掉「是旧 NFO 那部」的含义.
    - ``rejudge`` 按现规则重判: 把「只放行整理」放行过的旧 NFO 审核转回待确认, 并排一次缓存重刮 (只刮削, 不整理) 按现行规则重新判定
      (判成同一部则清掉, 否则按本次内容留在待确认); 只对 ``kind=nfo`` 且已「只放行整理」的项有效, 其余返回 409. 重刮任务 id 在 ``rescrape_task_ids``.
    - ``undo`` 撤销「是网上那部」: 去掉放行记录, 待审回到待确认 (只对 ``online`` 已处理的项有效).

    「只放行整理」只在库开了自动整理时才排整理 (整理只由用户本人发起; 库没开自动整理时不排, 返回 ``organize_ready``):
    旧 NFO 审核 (``kind=nfo``) 提交这一个文件的整理任务; 片长不符 (``kind=duration``) 为这份副本 (多段 CD 合计) 里还没整理的
    全部文件补排整理, 已有排队整理任务的不重复排; 片长不符只有 ``same``. 排出的整理任务仍过整理处理器里的门卡.
    每次选择都连同 ``note`` (用户的说明, 可空) 记进第二层, ``decided_by`` 见 ``_decided_by``.
    确认只管本条审核: 之后影片换了、或标称 / 实际片长与确认时不同, 片长不符会重新转回待审.

    「不是这部片」没有对应操作: 文件保持搁置, 请手动改番号后重新刮削 (重新刮削判定为同一部时待审随之清掉).
    已处理的项返回 409 (``undo`` 反过来: 没处理过返回 409).
    """
    decided_by = _decided_by()
    review = await repo.get_identity_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    media = await repo.get_media_file(review.media_file_id)
    metadata = await repo.get_metadata(review.metadata_id)
    if media is None or media.id is None or metadata is None:
        raise HTTPException(status_code=404, detail="影片或文件不存在")
    if req.action is IdentityAction.UNDO:
        undoable = (IdentityResolution.ONLINE, IdentityResolution.NFO)
        if review.status is not IdentityReviewStatus.RESOLVED or review.resolution not in undoable:
            raise HTTPException(status_code=409, detail="该项没有选过「是网上那部」或「是旧 NFO 那部」, 无可撤销")
        # 按点击前记下的状态撤销: 只去掉这一次点击放行的站 (别的原因留下的放行不动); 「是旧 NFO 那部」没有放行记录, 只转回待确认.
        released_by_click = (review.prev_state or {}).get("released_sites")
        cleared = (
            await repo.clear_released_snapshots(review.metadata_id, only=released_by_click)
            if review.resolution is IdentityResolution.ONLINE and released_by_click is not None
            else []
        )
        reopened = await repo.reopen_identity(review_id)
        if reopened is None:
            raise HTTPException(status_code=404, detail="待确认项不存在")
        logger.info("identity release undone", review_id=review_id, sites=cleared)
        rescrape = await _after_click(
            repo, review, metadata, "undo", released=cleared, note="撤销", decided_by=decided_by
        )
        return IdentityResolveResponse(
            review=_item(reopened, number=metadata.number, title=metadata.title, path=media.path),
            organize_task_ids=[],
            rescrape_task_ids=rescrape,
        )
    if req.action is IdentityAction.REJUDGE:
        try:
            reopened = await repo.rejudge_identity(review_id)
        except IdentityNotRejudgeable as exc:
            raise HTTPException(status_code=409, detail="只有「只放行整理」放行过的旧 NFO 审核可以重判") from exc
        if reopened is None:
            raise HTTPException(status_code=404, detail="待确认项不存在")
        logger.info("identity review reopened for rejudge", review_id=review_id)
        rescrape = await _after_click(
            repo, review, metadata, "rejudge", released=[], note=req.note or "按现规则重判", decided_by=decided_by
        )
        return IdentityResolveResponse(
            review=_item(reopened, number=metadata.number, title=metadata.title, path=media.path),
            organize_task_ids=[],
            rescrape_task_ids=rescrape,
        )
    if review.status is not IdentityReviewStatus.PENDING:
        raise HTTPException(status_code=409, detail="该项已处理")
    if review.kind is IdentityReviewKind.DURATION and req.action is not IdentityAction.SAME:
        raise HTTPException(status_code=422, detail="片长不符只能「只放行整理」")
    if req.action is IdentityAction.SAME or review.kind is IdentityReviewKind.DURATION:  # (fork, Q505)
        owner = await repo.get_library(media.library_id)
        if owner is not None and owner.auto_organize:  # 放行后会接着排整理
            refuse_unattended_organize()
    resolution = {
        IdentityAction.SAME: IdentityResolution.CONFIRMED,
        IdentityAction.NFO: IdentityResolution.NFO,
        IdentityAction.ONLINE: IdentityResolution.ONLINE,
    }[req.action]
    # 先放行再记已处理 (同一次点击放行了哪些站记进 prev_state, 撤销只撤这些); 记已处理在写锁内核对仍是待确认, 并发点击后到的返回 409.
    released: list[str] = []
    if req.action is IdentityAction.ONLINE:
        # 用户确认视频就是网上那部: 扣着不用的、被文件证据排除的站都改记 released (记比对维度), 之后刮削当支持方.
        released = await repo.release_held_snapshots(
            review.metadata_id, reason="用户在身份待审上选了「是网上那部」", include_excluded=True
        )
        logger.info("sources released by user", review_id=review_id, sites=released)
    try:
        resolved = await repo.resolve_identity(
            review_id,
            resolution,
            only_pending=True,
            prev_state={"status": str(review.status), "resolution": None, "released_sites": released},
        )
    except IdentityAlreadyResolved as exc:
        if released:
            await repo.clear_released_snapshots(review.metadata_id, only=released)
        raise HTTPException(status_code=409, detail="该项已处理") from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")

    rescrape: list[int] = []
    if req.action in (IdentityAction.NFO, IdentityAction.ONLINE):
        rescrape = await _after_click(
            repo,
            review,
            metadata,
            str(req.action),
            released=released,
            note=req.note or f"用户选了{enum_text(req.action)}",
            decided_by=decided_by,
        )
    else:
        # 「只放行整理」不改判定、不重刮, 只把谁定的、怎么说的记进第二层.
        await _record_decision(
            review,
            metadata,
            str(req.action),
            released=[],
            note=req.note or f"用户选了{enum_text(req.action)}",
            decided_by=decided_by,
        )
    task_ids: list[int] = []
    library = await repo.get_library(media.library_id)
    auto_organize = library is not None and library.auto_organize
    if review.kind is IdentityReviewKind.DURATION and auto_organize:
        # 片长不符是一份副本的问题: 整理这份副本里还没整理的全部文件 (门卡仍在: 同时有待确认的旧 NFO 审核的文件照样被拦).
        task_ids = await enqueue_organize_for_files(
            repo, await repo.duration_group_files(media.id), group_id=review.group_id
        )  # 放行后的整理回到拦下它的那一组
    elif review.kind is not IdentityReviewKind.DURATION and req.action is IdentityAction.SAME and auto_organize:
        for task, _reused in await repo.enqueue_organize(
            OrganizePayload(library_id=media.library_id, media_file_ids=[media.id]),
            group_id=review.group_id,  # 放行后的整理回到拦下它的那一组
        ):
            assert task.id is not None
            task_ids.append(task.id)
    logger.info("identity review resolved", review_id=review_id, action=str(req.action), organize_tasks=task_ids)
    return IdentityResolveResponse(
        review=_item(resolved, number=metadata.number, title=metadata.title, path=media.path),
        organize_task_ids=task_ids,
        rescrape_task_ids=rescrape,
        organize_ready=req.action in (IdentityAction.NFO, IdentityAction.ONLINE) or not task_ids,
    )
