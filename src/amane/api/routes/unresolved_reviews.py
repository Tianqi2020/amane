"""落盘前确认: 汇总整理时会被搁置的未决项, 以及封面待审的处理."""

import asyncio
import pathlib
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from ... import failures  # (fork)
from ...app.runtime import AppRuntime
from ...db.models import (
    ActorFieldReviewStatus,
    FacetKind,
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
    TaskType,
    UnresolvedKind,
)
from ...db.repo_types import FacetChange, FacetRename, MetadataFacetChange, WriteMode
from ...db.repos import (
    ActorFieldAlreadyResolved,
    ActorScrapeRunning,
    ImageAlreadyResolved,
    ImageReviewChanged,
    ImageReviewGroupRows,
    ImageReviewRow,
)
from ...db.repos.actor_field_reviews import SPLIT_REVIEW_FIELD  # (fork)
from ...db.repos.actor_split import new_split_batch  # (fork)
from ...db.repos.alias_reassign import new_alias_batch  # (fork)
from ...db.repos.unresolved import ReleaseFilter, UnresolvedItem
from ...db.repository import Repository
from ...handlers.actor_organize_followup import count_organize_released, requeue_organize_released
from ...handlers.models import ActorScrapePayload, CacheKind
from ...handlers.nfo_follow import follow_nfo  # (fork)
from ...handlers.organize_preflight import OrganizeGate, organize_preflight
from ...handlers.unresolved import enabled_kinds
from ...media.file_type import detect_media_type, is_image_mime
from ...media.pipeline import crop_poster_from_cover
from ...media.resource_store import internal_url_hash
from ...undo import new_batch  # (fork)
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..human_only import require_approval  # (fork)
from ..models.unresolved_reviews import (
    ActorFieldResolveResponse,
    ImageCandidate,
    ImageGroupCandidate,
    ImageGroupIssue,
    ImageGroupResolveResponse,
    ImageReviewAction,
    ImageReviewGroup,
    ImageReviewGroupListResponse,
    ImageReviewItem,
    ImageReviewListResponse,
    ImageReviewResolveRequest,
    ImageReviewResolveResponse,
    OrganizeChecklistItem,
    OrganizeChecklistResponse,
    UnresolvedCountResponse,
    UnresolvedFilm,
    UnresolvedGateHit,
    UnresolvedItemResponse,
    UnresolvedListResponse,
    UnresolvedNonBlocking,
    UnresolvedReleaseFilter,
    UnresolvedReleaseRequest,
    UnresolvedReleaseResponse,
    UnresolvedReleaseState,
    UnresolvedRequeueRequest,
    UnresolvedRequeueResponse,
    UnresolvedSummaryResponse,
    UnresolvedUnreleaseResponse,
)
from ..support.media_type import media_type_and_headers

logger = structlog.get_logger()


def item_key_of(item: UnresolvedItem) -> tuple[str, str]:
    return (item.kind.value, item.key)


router = APIRouter(prefix="/reviews", tags=["reviews"])


@router.get("/unresolved/count")
async def count_unresolved(repo: RepoDep, config: ConfigDep) -> UnresolvedCountResponse:
    """只数被挡的影片: 不跑 ``organize_preflight``."""
    summary = await repo.unresolved_summary(enabled_kinds(config.hot))
    return UnresolvedCountResponse(blocked_films=summary.blocked_films)


@router.get("/unresolved")
async def list_unresolved(
    repo: RepoDep,
    config: ConfigDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    release: Annotated[UnresolvedReleaseFilter | None, Query(description="只看被挡的 / 已人工放行的")] = None,
) -> UnresolvedListResponse:
    """有未决项的影片 (按番号排序, 分页) 与顶部汇总; 只算 ``nfo.gate_disabled_kinds`` 以外会挡落盘的类别."""
    kinds = enabled_kinds(config.hot)
    hits = await organize_preflight(repo, config.hot)
    summary, page, total = await repo.unresolved_overview(
        kinds,
        offset=offset,
        limit=limit,
        release=ReleaseFilter(release.value) if release else None,
        also_held={h.metadata_id for h in hits},
    )
    loose = await repo.nonblocking_facet_reviews(kinds)
    states = await repo.organize_gate_states([row[0] for row in page], kinds)
    films = []
    for metadata_id, number, title in page:
        state = states.get(metadata_id)
        items = state.items if state else []
        new = {item_key_of(i) for i in state.new_items} if state else set()
        override = state.override if state else None
        films.append(
            UnresolvedFilm(
                metadata_id=metadata_id,
                number=number,
                title=title,
                items=[
                    UnresolvedItemResponse(
                        kind=item.kind,
                        detail=item.detail,
                        tab=item.tab,
                        ref_id=item.ref_id,
                        subject=item.subject,
                        split=item.split,  # (fork)
                        alias_review=item.alias_review,  # (fork)
                        after_release=item_key_of(item) in new,
                    )
                    for item in items
                ],
                release=(
                    UnresolvedReleaseState.NONE
                    if override is None
                    else UnresolvedReleaseState.RELEASED
                    if state and state.released
                    else UnresolvedReleaseState.REOPENED
                ),
                release_note=override.note if override else "",
                released_at=override.created_at if override else None,
            )
        )
    return UnresolvedListResponse(
        summary=UnresolvedSummaryResponse(
            blocked_films=summary.blocked_films,
            released_films=summary.released_films,
            ready_films=summary.ready_films,
            pending_films=summary.pending_films,
            held_back_films=summary.held_back_films,
            gate_films={
                gate: len(ids) for gate in OrganizeGate if (ids := {h.metadata_id for h in hits if h.gate is gate})
            },
            gate_hits=[
                UnresolvedGateHit.model_validate(h, from_attributes=True)
                for h in sorted(
                    hits, key=lambda h: (list(OrganizeGate).index(h.gate), h.number.lower(), h.media_file_id)
                )
            ],
            nonblocking=UnresolvedNonBlocking(
                reviews=loose.reviews,
                by_kind=loose.by_kind,
                films=len(loose.film_numbers),
                film_numbers=loose.film_numbers,
            ),
            by_kind=summary.by_kind,
            gate_kinds=sorted(kinds, key=lambda k: list(UnresolvedKind).index(k)),
        ),
        films=films,
        total=total,
    )


@router.post("/unresolved/release")
async def release_unresolved(
    req: UnresolvedReleaseRequest, repo: RepoDep, config: ConfigDep
) -> UnresolvedReleaseResponse:
    """人工放行 (单部或多选): 记下这些片当前的未决项, 整理时不再搁置; 放行后出现新的未决项就照样挡下."""
    released, skipped = await repo.release_organize_gate(req.metadata_ids, enabled_kinds(config.hot), req.note)
    return UnresolvedReleaseResponse(released=released, skipped=skipped)


@router.delete("/unresolved/release/{metadata_id}")
async def unrelease_unresolved(metadata_id: int, repo: RepoDep) -> UnresolvedUnreleaseResponse:
    """撤销放行: 这部片的未决项重新挡落盘."""
    if not await repo.unrelease_organize_gate(metadata_id):
        raise HTTPException(status_code=404, detail="这部片没有放行记录")
    return UnresolvedUnreleaseResponse(metadata_id=metadata_id)


@router.post("/unresolved/requeue-organize")
async def requeue_organize(
    request: Request,
    repo: RepoDep,
    config: ConfigDep,
    runtime: RuntimeDep,
    dry_run: Annotated[bool, Query(description="默认只数会排多少, 不排队; 真排须显式 false 并带 confirm=true")] = True,
    confirm: Annotated[bool, Query(description="真排 (dry_run=false) 的确认; 只给用户在界面上点确认框后传")] = False,
    body: UnresolvedRequeueRequest | None = None,
) -> UnresolvedRequeueResponse:
    """重新整理已放行的片 (用户手动发起): 上次整理被待审项挡下、没整理过、现在门槛已放行 (改了设置或人工放行) 的文件排整理.

    真排只处理请求体里点名的文件 (预演给出的 ``media_file_ids``), 没给返回 422.
    不限开了自动整理的库; 排进去的任务照常受 ``worker.held_types`` 约束, 已排队的不重复排. 默认 ``dry_run=true`` 只数不排; 真排须 ``dry_run=false&confirm=true`` (前端确认框之后才传).
    排整理只由用户本人发起: 任何线程、脚本都不得调用真排, 预演可以调; 脚本真排要带用户同意的原话 (``api/human_only.py``)."""
    held = runtime.worker.is_paused or TaskType.ORGANIZE in config.hot.worker.held_types
    if dry_run:
        file_ids, films = await count_organize_released(repo, config.hot)
        return UnresolvedRequeueResponse(
            queued_files=len(file_ids), films=films, media_file_ids=file_ids, organize_held=held, dry_run=True
        )
    if not confirm:
        raise HTTPException(status_code=422, detail="真排整理须带 confirm=true (只由用户在界面确认后发起)")
    require_approval(request, organize=True)
    if body is None or not body.media_file_ids:
        raise HTTPException(status_code=422, detail="真排整理须带预演给出的 media_file_ids")
    queued = await requeue_organize_released(repo, config.hot, set(body.media_file_ids))
    return UnresolvedRequeueResponse(queued_files=queued, organize_held=held)


@router.post("/actor-field/{review_id}/resolve")
async def resolve_actor_field_review(review_id: int, repo: RepoDep) -> ActorFieldResolveResponse:
    """确认演员字段待审「保留库里现值」: 结案并记下时间; 之后的演员刮削候选没变就不重开这一行."""
    try:
        row = await repo.resolve_actor_field_review(review_id)
    except ActorScrapeRunning as e:  # (fork)
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ActorFieldAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条演员字段待审已处理") from e
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条演员字段待审")
    return ActorFieldResolveResponse(id=review_id, status=row.status.value)


@router.post("/actor-field/{review_id}/adopt")
async def adopt_actor_field_review(review_id: int, repo: RepoDep) -> ActorFieldResolveResponse:
    """确认演员资料来源待审「页面就是这个演员」: 结案, 这个站的身份判定记为采用 (之后每次演员刮削按它认), 并排一次按缓存的演员刮削把它并进字段.
    与「建议批量确认」里的「是同一人」同一条路径 (``ReviewSuggestService.confirm``)."""
    batch = new_batch()  # (fork) 确认和之后刮削并进的别名记在同一批, 撤销确认时一起退
    try:
        row = await repo.adopt_actor_source(review_id, batch=batch)
    except ActorScrapeRunning as e:  # (fork)
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ActorFieldAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条演员字段待审已处理") from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条演员字段待审")
    await repo.create_task(
        task_type=TaskType.ACTOR_SCRAPE,
        payload=ActorScrapePayload(
            actor_id=row.actor_id, use_cache={CacheKind.metadata, CacheKind.trans}, sync_nfo=True
        ),
    )
    return ActorFieldResolveResponse(id=review_id, status=row.status.value)


@router.post("/actor-field/{review_id}/reject")
async def reject_actor_field_review(review_id: int, repo: RepoDep, config: ConfigDep) -> ActorFieldResolveResponse:
    """(fork) 按别名认的片待审选「不是她的」: 待审里的片挪给展示名是这个别名的那一位.

    返回纠正批次号, 可经 ``POST /actors/withdraw-batches/{batch_id}/revert`` 撤销 (不进「修改记录」; NFO 里的名字按设置跟着改回)."""
    review = await repo.get_actor_field_review(review_id)
    if review is None or review.status is not ActorFieldReviewStatus.PENDING:
        raise HTTPException(status_code=404, detail="没有这条待审")
    batch_id = new_alias_batch(review.actor_id)
    try:
        done = await repo.reject_alias_review(review_id, batch_id)
    except ActorFieldAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条演员字段待审已处理") from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if done is None:
        raise HTTPException(status_code=404, detail="没有这条待审")
    plan, target = done
    change = FacetChange(  # 挪走的影片 NFO 里的名字跟着改
        renames=[FacetRename(kind=FacetKind.ACTOR, old=plan.holder_name, new=plan.alias)],
        changes=[MetadataFacetChange(metadata_id=i, before=[plan.holder_name], after=[plan.alias]) for i in plan.move],
    )
    await follow_nfo(repo, change, sync_nfo=True, enabled=config.hot.facet_dedup.sync_nfo)
    for actor_id in (review.actor_id, target):
        await repo.create_task(
            task_type=TaskType.ACTOR_SCRAPE, payload=ActorScrapePayload(actor_id=actor_id, offline=True)
        )
    return ActorFieldResolveResponse(id=review_id, status="resolved", batch_id=batch_id)


@router.post("/actor-field/{review_id}/split")
async def split_actor_field_review(review_id: int, repo: RepoDep, config: ConfigDep) -> ActorFieldResolveResponse:
    """(fork) 「可能混了两个人」的待审选「拆开」: 走现成的拆分, 两个条目各按缓存重算一次.

    返回纠正批次号, 可经 ``POST /actors/withdraw-batches/{batch_id}/revert`` 撤销 (不进「修改记录」; NFO 里的名字按设置跟着改回)."""
    review = await repo.get_actor_field_review(review_id)
    if review is None or review.status is not ActorFieldReviewStatus.PENDING or review.field != SPLIT_REVIEW_FIELD:
        raise HTTPException(status_code=404, detail="没有这条待定的拆分")
    plan = await repo.plan_actor_split(review.actor_id, forced=True)
    if plan.action != "split":
        raise HTTPException(status_code=409, detail=f"不能自动拆开: {plan.reason}")
    old = await repo.get_actor(review.actor_id)
    batch_id = new_split_batch(review.actor_id)
    new_id = await repo.split_actor(review.actor_id, plan, applied_by="user", batch_id=batch_id)
    if new_id is None:
        raise HTTPException(status_code=409, detail="拆分计划已过时, 请刷新后再试")
    if old is not None:  # (fork) 挪走的影片 NFO 里的名字跟着改
        change = FacetChange(
            renames=[FacetRename(kind=FacetKind.ACTOR, old=old.name, new=plan.new_name)],
            changes=[
                MetadataFacetChange(metadata_id=i, before=[old.name], after=[plan.new_name]) for i in plan.move_films
            ],
        )
        await follow_nfo(repo, change, sync_nfo=True, enabled=config.hot.facet_dedup.sync_nfo)
    row = await repo.resolve_actor_field_review(review_id, "split")
    for actor_id in (review.actor_id, new_id):
        await repo.create_task(
            task_type=TaskType.ACTOR_SCRAPE, payload=ActorScrapePayload(actor_id=actor_id, offline=True)
        )
    return ActorFieldResolveResponse(id=review_id, status=row.status.value if row else "resolved", batch_id=batch_id)


def _image_item(row: ImageReviewRow) -> ImageReviewItem:
    review = row.review
    assert review.id is not None
    return ImageReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=row.number,
        title=row.title,
        kind=review.kind,
        status=review.status,
        resolution=review.resolution,
        reason=review.reason,
        candidates=[ImageCandidate.model_validate(c) for c in review.candidates],
        chosen_url=review.chosen_url,
        note=review.note,
        updated_at=review.updated_at,
    )


@router.get("/images")
async def list_image_reviews(
    repo: RepoDep,
    status: ImageReviewStatus | None = ImageReviewStatus.PENDING,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ImageReviewListResponse:
    rows, total = await repo.page_image_reviews(status=status, metadata_id=metadata_id, offset=offset, limit=limit)
    return ImageReviewListResponse(items=[_image_item(row) for row in rows], total=total)


def _merge_candidates(rows: list[ImageReview]) -> list[ImageGroupCandidate]:
    """这部片各行的候选合成一份: 同一张图只列一次 (主选先, 其次各站, 本地图最后), 距离取第一个有值的."""
    order = {"primary": 0, "other": 1, "local": 2}
    merged: dict[tuple[str, str], ImageGroupCandidate] = {}
    for row in rows:
        assert row.id is not None
        for raw in row.candidates:
            cand = ImageGroupCandidate.model_validate({**raw, "review_id": row.id})
            key = ("local", "") if cand.role == "local" else ("", cand.url)  # 同一张网络图不分角色, 本地图只有一张
            have = merged.get(key)
            if have is None:
                merged[key] = cand
                continue
            if order.get(cand.role, 9) < order.get(have.role, 9):
                cand.distance = cand.distance if cand.distance is not None else have.distance
                merged[key] = cand
            elif have.distance is None and cand.distance is not None:
                have.distance = cand.distance
    return sorted(merged.values(), key=lambda c: order.get(c.role, 9))


async def _image_group(repo: Repository, group: ImageReviewGroupRows, *, pending: bool) -> ImageReviewGroup:
    undoable = False
    if not pending:
        cleared = [r.id for r in group.rows if r.id is not None and r.resolution is ImageReviewResolution.CLEARED]
        undoable = bool(cleared) and await repo.has_live_rejudge_log("image", cleared)  # (fork) 一组查一次
    return ImageReviewGroup(
        metadata_id=group.metadata_id,
        number=group.number,
        title=group.title,
        status=ImageReviewStatus.PENDING if pending else ImageReviewStatus.RESOLVED,
        issues=[
            ImageGroupIssue(
                id=row.id or 0,
                kind=row.kind,
                status=row.status,
                resolution=row.resolution,
                reason=row.reason,
                note=row.note,
            )
            for row in group.rows
        ],
        candidates=_merge_candidates(group.rows),
        rejudge_undoable=undoable,
        updated_at=max(row.updated_at for row in group.rows),
    )


@router.get("/organize-checklist")
async def organize_checklist(repo: RepoDep, config: ConfigDep) -> OrganizeChecklistResponse:
    """(fork, Q124) 整理前后的待办和现状. 只读: 不改设置, 不放行整理."""
    hot = config.hot
    schedules = await repo.list_schedules()
    enabled = sum(1 for schedule in schedules if schedule.enabled)
    server = "已配置" if hot.media_server.enabled else "未配置"
    push = "开" if hot.actor_scraping.auto_push else "关"

    def switch(on: bool) -> str:
        return "现在开着" if on else "现在关着"

    rows: list[tuple[str, str, bool | None, str]] = [
        ("emby_backup", "整理和推送之前备份 Emby", None, "程序看不到备份, 请自己确认"),
        ("actor_push", "推送演员到 Emby", None, f"Emby {server}, 自动推送{push}; 数据整理好后手动推送一次"),
        (
            "facet_auto_merge",
            "恢复分类查重自动合并",
            hot.facet_dedup.auto_merge,
            switch(hot.facet_dedup.auto_merge),
        ),
        ("facet_sync_nfo", "恢复分类查重同步 NFO", hot.facet_dedup.sync_nfo, switch(hot.facet_dedup.sync_nfo)),
        ("log_level", "日志级别改回 INFO", hot.logging.level != "DEBUG", f"现在是 {hot.logging.level}"),
        ("source_leftovers", "处理整理后源目录里剩下的旧文件", None, "整理完成后自己核对"),
        (
            "schedules",
            "启用定时任务",
            bool(schedules) and enabled == len(schedules),
            f"共 {len(schedules)} 个, 启用 {enabled} 个",
        ),
        ("emby_nfo_saver", "落盘之后关掉 Emby 库的 NFO 元数据保存器", None, "在 Emby 库设置里取消勾选"),
        (
            "emby_refresh",
            "打开「改写 NFO 后让 Emby 刷新」",
            hot.media_server.refresh_after_nfo,
            switch(hot.media_server.refresh_after_nfo),
        ),
    ]
    return OrganizeChecklistResponse(
        items=[OrganizeChecklistItem(key=k, title=t, done=d, detail=x) for k, t, d, x in rows]
    )


@router.get("/images/groups")
async def list_image_review_groups(
    repo: RepoDep,
    pending: bool = True,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ImageReviewGroupListResponse:
    """封面待审按影片合成的卡: 一部片一张, 列出它全部问题与全部候选; 分页与总数按片.

    ``pending`` 为真是还有待审问题的片 (只含待审的问题), 否则是都已结案的片 (含已结案的问题)."""
    groups, total = await repo.page_image_review_groups(
        pending=pending, metadata_id=metadata_id, offset=offset, limit=limit
    )
    return ImageReviewGroupListResponse(
        items=[await _image_group(repo, g, pending=pending) for g in groups], total=total
    )


@router.post("/images/groups/{metadata_id}/resolve")
async def resolve_image_review_group(
    metadata_id: int, req: ImageReviewResolveRequest, repo: RepoDep, runtime: RuntimeDep
) -> ImageGroupResolveResponse:
    """这部片所有待审的封面问题一起结案 (卡上选一张图 = 全部结案).

    - ``choose``: 候选里的一张作封面 (写进影片并锁定封面字段, 海报按新封面重裁), 这部片其余待审随之结案;
    - ``keep``: 保持现状; 这部片有「与已有图片不同」时不适用 (要选「用新图」或「保留本地图」), 422;
    - ``keep_local``: 保留本地图 (只在有「与已有图片不同」时), 其余问题记保持现状.
    """
    rows = await repo.pending_image_reviews(metadata_id)
    if not rows:
        raise HTTPException(status_code=409, detail="这部片没有待审的封面问题 (已处理)")
    has_local = any(row.kind is ImageReviewKind.LOCAL_DIFFERS for row in rows)
    if req.action is ImageReviewAction.KEEP_LOCAL and not has_local:
        raise HTTPException(status_code=422, detail="只有「与已有图片不同」可以选保留本地图")
    if req.action is ImageReviewAction.KEEP and has_local:
        raise HTTPException(status_code=422, detail="「与已有图片不同」要选「用新图」或「保留本地图」")
    seen = {row.id: row.fingerprint for row in rows if row.id is not None}  # (fork) 只结案用户看到的
    changed = False
    try:
        async with repo.cover_review_record(next(iter(seen)), metadata_id, *list(seen)[1:]):  # (fork, Q592) 可撤销
            if req.action is ImageReviewAction.CHOOSE:
                if not req.url:
                    raise HTTPException(status_code=422, detail="选定封面要给出候选的网址")
                owner = next(
                    (
                        r
                        for r in rows
                        if any(c.get("url") == req.url and c.get("role") != "local" for c in r.candidates)
                    ),
                    None,
                )
                if owner is None or owner.id is None:
                    raise HTTPException(status_code=422, detail="这个网址不在候选里")
                # 认领一行 (记成仍挡落盘的「处理中」), 写完影片数据再结案; 同片其余待审随之结案, 写失败整组退回待审.
                if await repo.claim_image_review(owner.id, req.url) is None:
                    raise HTTPException(status_code=404, detail="封面待审不存在")
                try:
                    await _apply_chosen_cover(repo, runtime, owner, req.url)
                    done = await repo.finish_image_review(owner.id, seen=seen)
                except ImageReviewChanged:  # 别处刚改的状态不退回; 封面已写进影片, 记录照存
                    changed, done = True, owner
                except BaseException:
                    await repo.reopen_image_review(owner.id)
                    raise
                if done is None:
                    raise HTTPException(status_code=404, detail="封面待审不存在")
            else:
                keep_local = req.action is ImageReviewAction.KEEP_LOCAL
                await repo.settle_image_review_group(metadata_id, keep_local=keep_local, seen=seen)
    except ImageAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这部片的封面待审已处理") from e
    if changed:
        raise HTTPException(status_code=409, detail=_CHANGED_MEANWHILE)
    still = {r.id for r in await repo.pending_image_reviews(metadata_id)}
    return ImageGroupResolveResponse(metadata_id=metadata_id, resolved=[i for i in seen if i not in still])


LOCAL_IMAGE_MAX_BYTES = 40 * 1024 * 1024
"""本地已有图片的读取上限 (封面 / 剧照远小于此; 防止读到异常大的文件)."""


def _local_image_file(path_text: str, roots: list[str]) -> pathlib.Path:
    """候选里记的本地图路径 → 可读的图片文件; 不在库根目录下、不是图片、读不到都抛 ``HTTPException``.

    路径来自库里存的审核行 (不由请求给出); 仍按真实路径 (``resolve``, 跟随符号链接与 ``..``) 核对必须落在某个库根目录之内,
    并按内容判定为图片. 只读, 不写盘."""
    try:
        resolved = pathlib.Path(path_text).resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="本地图片不存在或读不到") from exc
    inside = False
    for root in roots:
        try:
            if resolved.is_relative_to(pathlib.Path(root).resolve(strict=True)):
                inside = True
                break
        except OSError, ValueError:
            continue
    if not inside:
        raise HTTPException(status_code=403, detail="只能读取库目录下的图片")
    if not resolved.is_file() or not is_image_mime(detect_media_type(resolved)):
        raise HTTPException(status_code=415, detail="不是图片文件")
    if resolved.stat().st_size > LOCAL_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="图片文件过大")
    return resolved


@router.get("/images/{review_id}/local", response_class=FileResponse)
async def image_review_local_file(review_id: int, repo: RepoDep) -> FileResponse:
    """图片待审里「本地已有」那张图的内容 (``role=local`` 的候选): 浏览器打不开服务器上的本地 / UNC 路径, 由这里只读返回.

    路径取自库里存的审核行, 不接受请求给的路径; 只回放库根目录下、按内容判定为图片的文件, 读不到 404, 在库外 403."""
    review = await repo.get_image_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="审核行不存在")
    path_text = next((str(c.get("url") or "") for c in review.candidates if c.get("role") == "local"), "")
    if not path_text:
        raise HTTPException(status_code=404, detail="这条审核没有本地图片")
    roots = [root for library in await repo.list_libraries() for root in library.roots]
    path = await asyncio.to_thread(_local_image_file, path_text, roots)
    media_type, headers = media_type_and_headers(path)
    headers["Cache-Control"] = "no-cache"
    return FileResponse(path=path, media_type=media_type, headers=headers)


def _chosen(review: ImageReview, url: str | None) -> str:
    if not url:
        raise HTTPException(status_code=422, detail="选定封面要给出候选的网址")
    allowed = {c.get("url") for c in review.candidates if c.get("role") != "local"}
    if url not in allowed:
        raise HTTPException(status_code=422, detail="这个网址不在候选里")
    return url


def _urls_of_site(metadata: Metadata, site: str, field: str) -> set[str]:
    """来源站 ``site`` 的各份快照里给过的这个字段的网址 (快照键如 ``r18dev:zh_cn`` 按冒号前的站名算)."""
    found: set[str] = set()
    for key, snapshot in (metadata.raw or {}).items():
        if key.split(":", 1)[0] == site and isinstance(snapshot, dict):
            urls = snapshot.get(field)
            if isinstance(urls, list):
                found.update(u for u in urls if isinstance(u, str))
    return found


_CHANGED_MEANWHILE = "这条封面待审已被别处改动, 封面已写入影片, 请刷新核对"


async def _apply_chosen_cover(repo: Repository, runtime: AppRuntime, review: ImageReview, url: str) -> None:
    """把选定的封面写进影片 (锁定封面字段), 并让海报跟着新封面走.

    海报: 当场用新封面按设置的比例裁出来 (沿用刮削时的裁切条件: 开着裁切、类型允许、封面是封套图; 不满足就不裁也不锁), 手动写入并锁定, 之后重刮 (打码还原后会自动重刮) 也不会换回旧封面裁的; 当场裁不了
    (图取不到等) 时, 退而丢掉旧封面派生的内部海报和与原主选封面同站的外链海报 (它们大概率也是错的), 不加锁, 重刮时封面
    锁着就用库里这张封面来裁 (见 ``ScrapeHandler``)."""
    metadata = await repo.get_metadata(review.metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    old_primary_site = next((str(c.get("site") or "") for c in review.candidates if c.get("role") == "primary"), "")
    rest = [u for u in metadata.thumb_urls if u != url]
    await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, thumb_urls=[url, *rest], undo=False)
    poster: str | None = None
    try:
        poster = await crop_poster_from_cover(
            url, runtime.resource_store, runtime.web_client, runtime.config.hot, metadata.content_type
        )
    except Exception as exc:
        logger.warning("crop poster from chosen cover failed", metadata_id=review.metadata_id, exc_info=True)
        failures.item(  # (fork)
            "chosen_cover",
            review.metadata_id,
            "有 {n} 部影片按所选封面裁海报没做成, 海报还是旧图",
            f"影片 {review.metadata_id}: {exc}",
            hint="请到影片页手动换海报",
        )
    if poster is not None:
        await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, poster_urls=[poster], undo=False)
        return
    wrong = _urls_of_site(metadata, old_primary_site, "poster_urls") if old_primary_site else set()
    posters = [u for u in metadata.poster_urls if internal_url_hash(u) is None and u not in wrong]
    if posters != metadata.poster_urls:
        await repo.update_metadata(review.metadata_id, mode=WriteMode.AUTO, poster_urls=posters)


async def _settle_cover(
    repo: Repository,
    runtime: AppRuntime,
    review: ImageReview,
    url: str | None,
    resolution: ImageReviewResolution,
) -> ImageReview | None:
    review_id = review.id or 0
    if url is None:
        return await repo.settle_image_review(review_id, resolution)
    # 选定封面: 先认领 (记成仍挡落盘的「处理中」), 写完影片数据再结案; 写失败退回待审.
    if await repo.claim_image_review(review_id, url) is None:
        return None
    try:
        await _apply_chosen_cover(repo, runtime, review, url)
        return await repo.finish_image_review(review_id)
    except ImageReviewChanged:  # 别处刚改的状态不退回, 交给调用方报 409
        raise
    except BaseException:
        await repo.reopen_image_review(review_id)
        raise


@router.post("/images/{review_id}/resolve")
async def resolve_image_review(
    review_id: int, req: ImageReviewResolveRequest, repo: RepoDep, runtime: RuntimeDep
) -> ImageReviewResolveResponse:
    """选定一张封面 (写进影片并锁定封面字段, 海报按新封面重裁), 或保持现状 / 保留本地图; 都结案.

    先在事务里认领这条待审 (还是待审才行, 并发的第二次得 409; 认领后是仍挡落盘的「处理中」), 再写影片数据, 最后结案; 写影片失败就把这条重开.

    (fork) 只给程序 / 脚本用 (界面按组处理), 界面没有入口.
    """
    review = await repo.get_image_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="没有这条封面待审")
    if review.status is not ImageReviewStatus.PENDING:
        raise HTTPException(status_code=409, detail="这条封面待审已处理")
    local_kind = review.kind is ImageReviewKind.LOCAL_DIFFERS
    if req.action is ImageReviewAction.KEEP_LOCAL and not local_kind:
        raise HTTPException(status_code=422, detail="只有「与已有图片不同」可以选保留本地图")
    if req.action is ImageReviewAction.KEEP and local_kind:
        raise HTTPException(status_code=422, detail="「与已有图片不同」要选「用新图」或「保留本地图」")
    url = _chosen(review, req.url) if req.action is ImageReviewAction.CHOOSE else None
    resolution = {
        ImageReviewAction.CHOOSE: ImageReviewResolution.CHOSEN,
        ImageReviewAction.KEEP_LOCAL: ImageReviewResolution.KEEP_LOCAL,
        ImageReviewAction.KEEP: ImageReviewResolution.KEPT,
    }[req.action]
    changed = False
    row: ImageReview | None = None
    try:
        async with repo.cover_review_record(review_id, review.metadata_id):  # (fork) 可退回待审
            try:
                row = await _settle_cover(repo, runtime, review, url, resolution)
            except ImageReviewChanged:
                changed = True  # 封面已写进影片, 记录照存
    except ImageAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条封面待审已处理") from e
    if changed:
        raise HTTPException(status_code=409, detail=_CHANGED_MEANWHILE)
    if row is None:  # 认领 / 结案时这条已不在 (影片被删、级联删除)
        raise HTTPException(status_code=404, detail="封面待审不存在")
    return ImageReviewResolveResponse(id=review_id, status=row.status, resolution=row.resolution)
