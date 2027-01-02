from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Response  # (fork)

from ...crawlers.r18dev.database import R18Unavailable  # (fork)
from ...crawlers.r18dev_version import imported_at
from ...db.models import (
    FAVORITE_FACET_KINDS,
    SCRAPE_FACET_KINDS,
    FacetKind,
    FacetNameRevert,
    FacetRuleOrigin,
    FacetSortField,
    SortOrder,
)
from ...db.repo_types import FacetBatchResult, FacetItem, FacetRename, MetadataFacetChange
from ...db.repos import SeriesProgress  # (fork)
from ...db.review_sort import FilmRuleSortField  # (fork)
from ...handlers.facet_names_sync import NAME_KINDS, excludes, orders, unmapped_report
from ...handlers.nfo_field_sync import nfo_sync_payload  # (fork)
from ...handlers.tag_translation import follow_tag_translations
from ...operator_context import refuse_unattended_organize  # (fork)
from ...undo import new_batch
from ...utils.model import to_resp
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    FacetBatchAction,
    FacetBatchRequest,
    FacetBatchResponse,
    FacetFilmRuleListResponse,  # (fork)
    FacetFilmRuleResponse,
    FacetListResponse,
    FacetMergeRequest,
    FacetNameRevertListResponse,  # (fork)
    FacetNameRevertResponse,
    FacetRenameRequest,
    FacetResponse,
    FacetRuleBatchRequest,
    FacetRuleBatchResponse,
    FacetRuleListResponse,
    FacetRuleResponse,
    LockedPendingApplyRequest,  # (fork)
    LockedPendingApplyResponse,
    LockedPendingItem,
    LockedPendingResponse,
    UnmappedByFilm,
    UnmappedByFilmBrand,
    UnmappedFacetName,
    UnmappedFacetResponse,
    UserTagResponse,
    UserTagsCreateRequest,
    UserTagsCreateResponse,
)
from ..support.facet_covers import FACET_LIST_MAX, facet_covers  # (fork)
from ..support.facet_sync import submit_change_sync, submit_delete_sync, submit_nfo_sync
from ..support.search_text import SearchText
from ..support.undo_header import offer_undo

logger = structlog.get_logger()

router = APIRouter(prefix="/facets", tags=["facets"])


def _facet_response(item: FacetItem, progress: SeriesProgress | None = None) -> FacetResponse:
    return FacetResponse(
        id=item.id,
        name=item.name,
        count=item.count,
        series_total=progress.total if progress else None,  # (fork)
        series_owned=progress.owned if progress else None,  # (fork)
        is_favorite=item.is_favorite,
        inactive=item.inactive,
        matched_name=item.matched_name,
    )


async def _series_progress(repo: RepoDep, kind: FacetKind, ids: list[int]) -> dict[int, SeriesProgress]:
    """(fork) 只有系列分类有补全进度."""
    return await repo.series_catalog_progress(ids) if kind is FacetKind.SERIES else {}


@router.post("/user_tag")
async def create_user_tags(req: UserTagsCreateRequest, repo: RepoDep) -> UserTagsCreateResponse:
    """按名称取回或新建用户标签; 已存在的名称直接复用, 响应与入参同序."""
    tags, created = await repo.ensure_user_tags(req.names)
    logger.info("user tags ensured", requested=len(req.names), created=created)
    return UserTagsCreateResponse(items=[to_resp(UserTagResponse, tag) for tag in tags], created=created)


def _revert_response(row: FacetNameRevert) -> FacetNameRevertResponse:
    return FacetNameRevertResponse(
        id=row.id or 0,
        kind=str(row.kind),
        task_id=row.task_id,
        names_sample=list(row.names_sample),
        name_count=len(row.name_keys),
        created_at=row.created_at,
    )


@router.get("/names-reverts")
async def list_name_reverts(repo: RepoDep) -> FacetNameRevertListResponse:
    """撤回过「同步片商 / 厂牌名」的标记 (新的在前): 名字落在标记里的牌子, 之后的同步跳过, 清掉标记才重新处理."""
    return FacetNameRevertListResponse(items=[_revert_response(r) for r in await repo.list_reverts()])


@router.delete("/names-reverts/{revert_id}", status_code=204)
async def clear_name_revert(revert_id: int, repo: RepoDep) -> None:
    """清掉一个「撤销过」标记: 之后的同步重新按规则处理这些牌子 (本身不改库里的名字与规则)."""
    if not await repo.clear_revert(revert_id):
        raise HTTPException(status_code=404, detail="没有这个标记")
    logger.info("facet name revert marker cleared", revert_id=revert_id)


@router.get("/film-rules")
async def list_film_rules(
    repo: RepoDep,
    kind: Annotated[FacetKind | None, Query(description="只看片商 (studio) 或发行商 (publisher)")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    sort: FilmRuleSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> FacetFilmRuleListResponse:
    """逐片结论 (影片 + 字段 + 来源名 → 显示名, 新的在前), 只读: 「同步片商 / 厂牌名」把名字按片改成各自牌子的显示名时记下, 重刮时照此写回."""
    if kind is not None and kind not in NAME_KINDS:
        raise HTTPException(status_code=400, detail="只有片商和发行商有逐片结论")
    rows, total = await repo.list_film_rules(kind, offset=offset, limit=limit, sort=sort, order=order)
    return FacetFilmRuleListResponse(
        items=[
            FacetFilmRuleResponse(
                id=row.id or 0,
                kind=str(row.kind),
                metadata_id=row.metadata_id,
                number=number,
                source_name=row.source_name,
                target_name=row.target_name,
                task_id=row.task_id,
                created_at=row.created_at,
            )
            for row, number in rows
        ],
        total=total,
    )


@router.get("/{kind}")
async def list_facets(
    kind: FacetKind,
    repo: RepoDep,
    search: Annotated[SearchText, Query()] = None,
    favorite: Annotated[bool | None, Query(description="Filter by favorite marker")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=FACET_LIST_MAX)] = 50,  # (fork) 分类页「全部」一次取完
    sort_by: Annotated[FacetSortField, Query(description="Sort field")] = FacetSortField.NAME,
    order: Annotated[SortOrder, Query(description="Sort order")] = SortOrder.ASC,
    with_cover: Annotated[bool, Query(description="(fork) 每项附代表影片的海报")] = False,
) -> FacetListResponse:
    # 传了参数就要求该分类支持收藏, 与取值无关; 静默忽略会让调用方以为筛选生效.
    if favorite is not None and kind not in FAVORITE_FACET_KINDS:
        raise HTTPException(status_code=400, detail="该分类不支持收藏")
    items, total = await repo.list_facets(
        kind, search=search, favorite=favorite, offset=offset, limit=limit, sort_by=sort_by, order=order
    )
    progress = await _series_progress(repo, kind, [i.id for i in items])  # (fork)
    return FacetListResponse(
        items=[_facet_response(i, progress.get(i.id)) for i in items],
        total=total,
        covers=await facet_covers(repo, kind, [i.id for i in items]) if with_cover else None,  # (fork) 海报模式
    )


@router.get("/{kind}/unmapped")
async def list_unmapped_facets(kind: FacetKind, repo: RepoDep, runtime: RuntimeDep) -> UnmappedFacetResponse:
    """库里在用的片商 / 发行商名字中, r18dev 没有对应、对应不唯一或按片反查也认不回的 (影片多的在前); 只读, 不改库.

    名字比对认不出来的名字会再逐片按番号查 r18dev 的牌子 (按片认得的不列出), 每个名字附上按片统计.
    r18dev 没配置时 ``available`` 为假, 清单为空.
    """
    if kind not in NAME_KINDS:
        raise HTTPException(status_code=400, detail="只有片商和发行商有显示名映射")
    db = runtime.r18_db
    if db is None:
        return UnmappedFacetResponse(available=False, items=[], total=0)
    names = runtime.config.hot.facet_names
    stamp = imported_at(runtime.config.cold.data_dir)  # 孪生与泛称按数据包的导入时间缓存, 数据包不变就不重算
    try:
        rows = await unmapped_report(repo, db, kind, orders(names)[kind], excludes(names)[kind], stamp)
    except R18Unavailable as exc:  # (fork) 连不上和「没配置」「清单为空」分开
        raise HTTPException(status_code=503, detail=f"{exc.detail}, 稍后再试") from exc
    return UnmappedFacetResponse(
        available=True,
        items=[
            UnmappedFacetName(
                name=item.name,
                count=item.count,
                reason=item.reason.value,
                by_film=None
                if item.by_film is None
                else UnmappedByFilm(
                    films=item.by_film.films,
                    resolved=item.by_film.resolved,
                    not_in_r18=item.by_film.not_in_r18,
                    no_brand=item.by_film.no_brand,
                    name_brands=item.by_film.name_brands,
                    brands=[
                        UnmappedByFilmBrand(name=b.name, ids=list(b.ids), films=b.films, usable=b.usable)
                        for b in item.by_film.brands
                    ],
                ),
            )
            for item in rows
        ],
        total=len(rows),
    )


def _require_lockable(kind: FacetKind) -> None:
    if kind not in SCRAPE_FACET_KINDS:
        raise HTTPException(status_code=400, detail="该分类没有字段锁")


@router.get("/{kind}/locked-pending")
async def list_locked_pending(kind: FacetKind, repo: RepoDep) -> LockedPendingResponse:
    """(fork) 「锁住未改」: 用户锁住这一分类字段、而统一写法 (改名、合并、别名、去重) 没改的影片."""
    _require_lockable(kind)
    rows = await repo.list_locked_pending(kind)
    return LockedPendingResponse(
        items=[
            LockedPendingItem(metadata_id=c.metadata_id, number=number, before=c.before, after=c.after)
            for number, c in rows
        ]
    )


@router.post("/{kind}/locked-pending/apply")
async def apply_locked_pending(
    kind: FacetKind, req: LockedPendingApplyRequest, repo: RepoDep, response: Response, config: ConfigDep
) -> LockedPendingApplyResponse:
    """(fork) 用户确认后强行改清单里勾选的几处; 锁本身不动. 开了 NFO 同步时同步本来就要进 NFO 的那部分."""
    _require_lockable(kind)
    confirmed = [MetadataFacetChange(metadata_id=i.metadata_id, before=i.before, after=i.after) for i in req.items]
    batch = new_batch()
    nfo: dict[int, list[FacetRename]] = {}
    applied = await repo.apply_locked_pending(kind, confirmed, batch=batch, nfo_renames=nfo)
    offer_undo(response, batch, len(applied))
    groups: dict[tuple[tuple[str, str, tuple[str, ...]], ...], list[int]] = {}
    for metadata_id, renames in nfo.items():  # 挡下的那一步本来只改库的不在里面
        groups.setdefault(tuple((r.old, r.new, tuple(r.extra)) for r in renames), []).append(metadata_id)
    payloads = [
        nfo_sync_payload(
            [FacetRename(kind=kind, old=old, new=new, extra=list(extra)) for old, new, extra in key], films
        )
        for key, films in groups.items()
    ]
    sync = await submit_nfo_sync(repo, config, payloads)
    logger.info("locked facet films forced", kind=kind, changed=len(applied), nfo_sync_tasks=sync)
    return LockedPendingApplyResponse(changed=len(applied), skipped=len(confirmed) - len(applied))


@router.get("/{kind}/rules")
async def list_facet_rules(  # (fork)
    kind: FacetKind,
    repo: RepoDep,
    origin: Annotated[
        FacetRuleOrigin | None,
        Query(
            description="只看这种来路: manual 人手建的 (默认界面只列它); r18dev 导入的罗马字 / 日文对照词典; 不传为全部"
        ),
    ] = None,
    q: Annotated[str | None, Query(max_length=200, description="来源名或目标名包含这段文字 (不分大小写)")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> FacetRuleListResponse:
    """规则分页列表. r18dev 导入的对照表有几千条, 必须分页取 (一次取全会让界面卡死)."""
    if kind not in SCRAPE_FACET_KINDS:
        raise HTTPException(status_code=400, detail="该分类不支持规则")
    try:
        # (fork)
        rules, total = await repo.list_facet_rules_page(kind, origin=origin, query=q, offset=offset, limit=limit)
        counts = await repo.count_facet_rules_by_origin(kind)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return FacetRuleListResponse(
        items=[
            FacetRuleResponse(
                id=r.id or 0,
                kind=str(r.kind),
                source_name=r.source_name,
                action=str(r.action),
                target_name=r.target_name,
                origin=str(r.origin),  # (fork)
                evidence=r.evidence,
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
            for r in rules
        ],  # (fork)
        total=total,
        counts={str(o): n for o, n in counts.items()},
    )


@router.post("/{kind}/rules/batch/delete")
async def batch_delete_facet_rules(
    kind: FacetKind, req: FacetRuleBatchRequest, repo: RepoDep
) -> FacetRuleBatchResponse:
    """批量删除规则, 单个事务; 不回填历史 Metadata.

    规则是独立实体, 因此不并入分类的动作信封. 动作进路径而非 body: 只有删除一种, 与
    ``/media/batch/delete`` 同形. 不存在的 id 与不属于该 kind 的 id 都计入 ``missing`` 而不报 404.
    """
    if kind not in SCRAPE_FACET_KINDS:
        raise HTTPException(status_code=400, detail="该分类不支持规则")
    deleted, missing = await repo.batch_delete_facet_rules(kind, req.rule_ids)
    logger.info("facet rules batch deleted", kind=kind, deleted=deleted, missing=missing)
    return FacetRuleBatchResponse(deleted=deleted, missing=missing)


@router.post("/{kind}/batch")
async def batch_facets(  # (fork)
    kind: FacetKind, req: FacetBatchRequest, repo: RepoDep, response: Response, config: ConfigDep
) -> FacetBatchResponse:
    """对一批分类执行同一个动作, 单个事务.

    不存在的 id 计入 ``missing`` 而不报 404 — 批量请求里某个 id 已失效不该让整批无结果. 动作语义
    与扩展位见 ``FacetBatchAction``; 收藏类动作要求分类可收藏, 否则 400, 删除不受限.
    """
    if req.action is not FacetBatchAction.DELETE and kind not in FAVORITE_FACET_KINDS:
        raise HTTPException(status_code=400, detail="该分类不支持收藏")
    batch = new_batch()  # (fork)
    match req.action:
        case FacetBatchAction.FAVORITE:
            result = await repo.set_facets_favorite(kind, req.facet_ids, is_favorite=True, batch=batch)
        case FacetBatchAction.UNFAVORITE:
            result = await repo.set_facets_favorite(kind, req.facet_ids, is_favorite=False, batch=batch)
        case FacetBatchAction.DELETE:
            removed: dict[str, set[int]] = {}  # (fork)
            changed, missing = await repo.batch_delete_facets(
                kind, req.facet_ids, add_rule=req.add_rule, removed_names=removed
            )
            await submit_delete_sync(repo, config, kind, removed)
            result = FacetBatchResult(changed=changed, unchanged=0, missing=missing)
    logger.info(
        "facets batch",
        kind=kind,
        action=req.action,
        changed=result.changed,
        unchanged=result.unchanged,
        missing=result.missing,
    )
    if req.action is not FacetBatchAction.DELETE:  # (fork)
        offer_undo(response, batch, result.changed)
    return FacetBatchResponse(
        changed=result.changed,
        unchanged=result.unchanged,
        missing=result.missing,
    )


@router.get("/{kind}/{facet_id}")
async def get_facet(kind: FacetKind, facet_id: int, repo: RepoDep) -> FacetResponse:
    item = await repo.get_facet(kind, facet_id)
    if item is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    return _facet_response(item, (await _series_progress(repo, kind, [item.id])).get(item.id))  # (fork)


@router.post("/{kind}/merge")
async def merge_facets(kind: FacetKind, req: FacetMergeRequest, repo: RepoDep, config: ConfigDep) -> FacetResponse:
    """将 source_ids 合并入 target_id: 关联迁移到 target, source 实体被删除.

    片商 / 发行商 / 系列 / 演员合并后, 开了 NFO 同步时提交同步任务, 把受影响影片 NFO 里的旧名改成新名.
    """
    if req.reorganize:  # (fork, Q505)
        refuse_unattended_organize()
    try:
        change = await repo.merge_facets_change(kind, req.target_id, req.source_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if change.item is None:  # (fork)
        raise HTTPException(status_code=404, detail="分类不存在")
    await follow_tag_translations(repo, kind, change)  # (fork)
    sync = await submit_change_sync(repo, config, kind, change, reorganize=req.reorganize)
    logger.info("facets merged", kind=kind, target_id=req.target_id, source_ids=req.source_ids, nfo_sync_tasks=sync)
    return _facet_response(change.item)


@router.patch("/{kind}/{facet_id}")
async def rename_facet(
    kind: FacetKind, facet_id: int, req: FacetRenameRequest, repo: RepoDep, config: ConfigDep
) -> FacetResponse:
    """新名称与另一实体冲突时返回 409 (应使用合并). 片商 / 发行商 / 系列 / 演员改名后同样同步 NFO."""
    if req.reorganize:  # (fork, Q505)
        refuse_unattended_organize()
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="名称不能为空")
    try:
        change = await repo.rename_facet_change(kind, facet_id, name)  # (fork)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if change.item is None:  # (fork)
        raise HTTPException(status_code=404, detail="分类不存在")
    await follow_tag_translations(repo, kind, change)  # (fork)
    sync = await submit_change_sync(repo, config, kind, change, reorganize=req.reorganize)
    logger.info("facet renamed", kind=kind, facet_id=facet_id, name=name, nfo_sync_tasks=sync)
    return _facet_response(change.item)
