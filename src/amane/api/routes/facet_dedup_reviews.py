"""分类重名审核: 查重没有把握的组等人确认, 以及已合并的组可以撤销."""

import time
from typing import Annotated, Any
from weakref import WeakKeyDictionary

import structlog
from fastapi import APIRouter, HTTPException, Query, Response

from ... import failures  # (fork)
from ...db.models import FacetDedupReview, FacetDedupSource, FacetDedupStatus, FacetKind, SortOrder
from ...db.repo_types import BATCH_HOLD_KEY, FacetGroupDraft
from ...db.repos.facet_dedup_reviews import FILM_LIST_LIMIT
from ...db.review_sort import FacetDedupSortField
from ...handlers.nfo_field_sync import reverse_sync_payloads
from ...handlers.tag_translation import follow_tag_translations
from ...operator_context import refuse_unattended_organize  # (fork)
from ...parsing import is_vr_tag
from ...undo import new_batch  # (fork)
from ...utils.glyphs import to_target_glyphs
from ...utils.language import has_kana
from ...utils.script_lang import guess_name_script
from ..deps import ConfigDep, RepoDep
from ..models.facet_dedup_reviews import (
    FacetDedupActionResponse,
    FacetDedupBatchConfirmRequest,
    FacetDedupBatchConfirmResponse,
    FacetDedupBatchSuggestions,
    FacetDedupManualMergeRequest,
    FacetDedupMergeRequest,
    FacetDedupRejectRequest,
    FacetDedupReviewItem,
    FacetDedupReviewListResponse,
    FacetDedupSourcesResponse,
    FacetNameBrief,
    FacetNameFilmItem,
    FacetNameSourcesItem,
)
from ..support.facet_sync import submit_change_sync, submit_nfo_sync
from ..support.undo_header import offer_undo  # (fork)

logger = structlog.get_logger()

router = APIRouter(prefix="/facet-dedup-reviews", tags=["facet-dedup-reviews"])


_UNVERIFIED_SITE: dict[FacetDedupSource, str] = {FacetDedupSource.SOUGOUWIKI: "sougouwiki"}
"""建议只靠单个站点的别名 / 另一艺名得出的来源 → 站点名. 演员别名来源核对修好之前, 这类待审建议都按「未核实」提示."""


def _batch_hold(review: FacetDedupReview) -> Any:
    """待审行里记的「不进建议批量确认」原因 (没有或不是待审为 ``None``)."""
    if review.status is not FacetDedupStatus.PENDING:
        return None
    return review.affected.get(BATCH_HOLD_KEY) or None


def _item(review: FacetDedupReview, name_info: dict[str, FacetNameBrief] | None = None) -> FacetDedupReviewItem:
    assert review.id is not None
    sources = review.affected.get("sources", [])
    return FacetDedupReviewItem(
        id=review.id,
        kind=review.kind,
        names=list(review.names),
        counts=dict(review.counts),
        suggested_canonical=review.suggested_canonical,
        confidence=review.confidence,
        reason=review.reason,
        source=review.source,
        status=review.status,
        decided_canonical=review.decided_canonical,
        merged_names=[str(name) for name in sources] if review.status is not FacetDedupStatus.PENDING else [],
        created_at=review.created_at,
        decided_at=review.decided_at,
        name_info=name_info or {},
        unverified_site=(_UNVERIFIED_SITE.get(review.source) if review.status is FacetDedupStatus.PENDING else None),
        batch_hold=_batch_hold(review),
    )


BRIEF_TTL_SECONDS = 300.0
BRIEF_CACHE_MAX = 4096
WITH_SOURCES_MAX_LIMIT = 50
"""带来源概要的列表一页最多这么多项."""
BRIEF_FILMS = 5
"""列表里每个写法直接列出的影片数 (其余点开「来源」看, 可要求显示全部)."""
SOURCES_FILMS_MAX = 500
"""来源明细一次最多返回的影片数."""

_BRIEF_CACHES: WeakKeyDictionary[object, dict[tuple[FacetKind, str, int], tuple[float, FacetNameBrief]]] = (
    WeakKeyDictionary()
)
"""每个仓库一份: (分类, 写法, 审核行记的影片数) → (取得时间, 概要). 大标签的计数要扫快照, 不必每次打开页面都重算;
审核行记的 counts 不会变, 键不随合并而变, 所以合并 / 驳回 / 撤销接口会主动清掉这个仓库的缓存; 其余变化 5 分钟后过期."""


async def _name_brief(repo: RepoDep, kind: FacetKind, name: str, count: int) -> FacetNameBrief:
    cache = _BRIEF_CACHES.setdefault(repo, {})
    key = (kind, name, count)
    now = time.monotonic()
    hit = cache.get(key)
    if hit is not None and now - hit[0] < BRIEF_TTL_SECONDS:
        return hit[1]
    found = await repo.facet_name_sources(kind, name, limit=BRIEF_FILMS)
    # 语言只要站点集合 (带语言后缀的快照键), 单独用 DISTINCT 取, 不从计数里反推.
    guess = guess_name_script(name, await repo.facet_name_sites(kind, name), kind.value)
    brief = FacetNameBrief(
        script=guess.script,
        script_basis=guess.basis,
        total=found.total,
        sources=found.sources,
        inferred_sources=found.inferred_sources,
        films=[FacetNameFilmItem(**film.model_dump()) for film in found.films],
    )
    if len(cache) >= BRIEF_CACHE_MAX:
        cache.clear()
    cache[key] = (now, brief)
    return brief


async def _name_info(repo: RepoDep, review: FacetDedupReview, *, with_sources: bool) -> dict[str, FacetNameBrief]:
    """待审项里每个写法的文字判断和站点计数 (不含影片明细); 不带来源时只按字形判断, 计数取审核行当时记的."""
    result: dict[str, FacetNameBrief] = {}
    for name in review.names:
        if with_sources:
            result[name] = await _name_brief(repo, review.kind, name, review.counts.get(name, 0))
            continue
        guess = guess_name_script(name, (), review.kind.value)
        result[name] = FacetNameBrief(
            script=guess.script,
            script_basis=guess.basis,
            total=review.counts.get(name, 0),
            sources={},
            inferred_sources={},
        )
    return result


@router.get("")
async def list_facet_dedup_reviews(
    repo: RepoDep,
    status: Annotated[list[FacetDedupStatus] | None, Query()] = None,
    kind: FacetKind | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    with_sources: Annotated[bool, Query()] = False,
    sort: FacetDedupSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> FacetDedupReviewListResponse:
    """按创建时间倒序; ``status`` 可重复, 如待审、已自动合并.

    ``with_sources`` 开着时, 待审项带上每个写法的文字 / 语言判断和各站来源计数 (``name_info``): 一个请求带齐整页,
    不让界面逐行再请求; 影片明细仍走 ``/{id}/sources``. 计数在 SQL 里只取各站快照的这一个字段, 语言用的站点集合另用
    ``SELECT DISTINCT`` 只扫前 200 部影片; 结果在内存里缓存 5 分钟. 这时 ``limit`` 最大 50.
    """
    if with_sources and limit > WITH_SOURCES_MAX_LIMIT:
        raise HTTPException(status_code=422, detail=f"带来源概要时每页最多 {WITH_SOURCES_MAX_LIMIT} 项")
    rows, total = await repo.list_facet_dedup_reviews(
        statuses=status, kind=kind, offset=offset, limit=limit, sort=sort, order=order
    )
    items = [
        _item(
            row,
            await _name_info(repo, row, with_sources=with_sources) if row.status is FacetDedupStatus.PENDING else None,
        )
        for row in rows
    ]
    return FacetDedupReviewListResponse(items=items, total=total)


_BATCH_FAILURE_KEY = "facet_dedup_batch_confirm"
BATCH_LIST_LIMIT = 200
BATCH_SCAN_PAGE = 200


def batch_threshold(config: ConfigDep) -> float:
    """「建议批量确认」实际用的门槛 (分类重名、共演、演员来源三处共用): ``batch_confirm_threshold`` 与 ``min_confidence`` 里较小的一个 (大模型组不再直接合并, 两道门槛之间不留空档)."""
    facet = config.hot.facet_dedup
    return min(facet.batch_confirm_threshold, facet.min_confidence)


async def _batch_suggested(repo: RepoDep, config: ConfigDep, kind: FacetKind | None) -> list[FacetDedupReview]:
    """「建议批量确认」的待审组: 大模型给的组 (``source=llm``), 有建议名且在组内, 把握程度达到 ``facet_dedup.batch_confirm_threshold``,
    没有护栏命中 (``batch_hold``: 剔过成员 / 写法变体依据 / 系列片商或编号冲突 / 与判过不同的组重叠, 入待审时记下). 把握低、没有建议名、规则给的都不在里面 (逐条看)."""
    threshold = batch_threshold(config)
    found: list[FacetDedupReview] = []
    offset = 0
    while True:
        rows, total = await repo.list_facet_dedup_reviews(
            statuses=[FacetDedupStatus.PENDING], kind=kind, offset=offset, limit=BATCH_SCAN_PAGE
        )
        found.extend(
            r
            for r in rows
            if r.source is FacetDedupSource.LLM
            and r.confidence is not None
            and r.confidence >= threshold
            and r.suggested_canonical in r.names
            and len(r.names) >= 2
            and _batch_hold(r) is None
        )
        offset += BATCH_SCAN_PAGE
        if offset >= total:
            return found


@router.get("/batch-suggestions")
async def get_batch_suggestions(
    repo: RepoDep, config: ConfigDep, kind: FacetKind | None = None
) -> FacetDedupBatchSuggestions:
    """建议批量确认: 已有大模型裁决、把握度达到门槛 (``facet_dedup.batch_confirm_threshold``, 默认 0.9) 的待审组, 单独列出; 一键确认见 ``POST /batch-confirm``."""
    rows = await _batch_suggested(repo, config, kind)
    return FacetDedupBatchSuggestions(
        threshold=batch_threshold(config),
        total=len(rows),
        items=[_item(r) for r in rows[:BATCH_LIST_LIMIT]],
    )


@router.post("/batch-confirm")
async def batch_confirm(
    req: FacetDedupBatchConfirmRequest, repo: RepoDep, config: ConfigDep, response: Response
) -> FacetDedupBatchConfirmResponse:
    """把「建议批量确认」里的组按各自的建议名一次合并 (逐组走与 ``/merge`` 相同的路径, 同样排 NFO 同步、每组可单独撤销).

    只处理 ``items`` 里写法与建议名都没变、仍是建议批量确认项的组 (合并时写锁内再核对仍是待审), 其余记进 ``skipped``;
    某一组失败 (名字已变等) 不影响别的组, 记进 ``failed``. 合并的几组记在同一个修改记录批次 (应答头 ``X-Undo-Batch``), 可整批撤销."""
    batch = new_batch()  # (fork)
    if req.reorganize:  # (fork, Q505)
        refuse_unattended_organize()
    wanted = {item.id: item for item in req.items}
    rows = [
        r
        for r in await _batch_suggested(repo, config, req.kind)
        if r.id in wanted
        and frozenset(r.names) == frozenset(wanted[r.id].names)
        and r.suggested_canonical == wanted[r.id].suggested_canonical
    ]
    found = {r.id for r in rows}
    skipped = [i for i in wanted if i not in found]
    broken = False
    merged: list[int] = []
    failed: dict[int, str] = {}
    sync_ids: list[int] = []
    for row in rows:
        assert row.id is not None and row.suggested_canonical is not None
        try:
            result = await _merge_review(
                row.id,
                # (fork) 带 names: 这期间行被重新查重换掉的话对不上, 不合并.
                FacetDedupMergeRequest(
                    canonical=row.suggested_canonical, names=list(row.names), reorganize=req.reorganize
                ),
                repo,
                config,
                batch=batch,
            )
        except HTTPException as exc:
            failed[row.id] = str(exc.detail)
            continue
        except Exception as exc:
            # (fork) 每组单独提交: 中途抛错也要把已合并的报回去. 出错这一组可能已经合并、只是 NFO 同步没排上.
            logger.error("facet dedup batch confirm failed", review_id=row.id, exc_info=True)
            failures.note(
                _BATCH_FAILURE_KEY,
                "批量确认分类重名出错",
                exc,
                threshold=1,
                hint="请到分类重名里核对这几组是否已合并、NFO 是否已同步",
            )
            broken = True
            failed[row.id] = f"合并时出错 ({type(exc).__name__}), 请刷新核对这一组是否已合并、NFO 是否已同步"
            continue
        merged.append(row.id)
        sync_ids.extend(result.sync_task_ids)
    if merged and not broken:
        failures.ok(_BATCH_FAILURE_KEY)
    offer_undo(response, batch, len(merged) + broken)  # (fork) 出错那组可能已经合并
    logger.info("facet dedup batch confirmed", merged=len(merged), failed=len(failed), skipped=len(skipped))
    return FacetDedupBatchConfirmResponse(merged=merged, failed=failed, skipped=skipped, sync_task_ids=sync_ids)


@router.get("/{review_id}/sources")
async def get_facet_dedup_review_sources(
    review_id: int, repo: RepoDep, limit: Annotated[int, Query(ge=1, le=SOURCES_FILMS_MAX)] = FILM_LIST_LIMIT
) -> FacetDedupSourcesResponse:
    """这一组里每个写法的信息来源: 各站点涉及的影片数, 以及前 20 部影片 (番号、给出该写法的站点).

    来源按影片各站原始快照现算 (SQL 里只取这一个字段), 写法或会被别名规则 / 标签译名改写成它的原文逐字出现在哪几个站的
    快照里就算哪几个站 (旧 NFO 为 ``local_nfo``); 都找不到的影片退回字段的主取值站, 记入 ``inferred_sources``,
    其 ``exact`` 为 false. 不需要重新刮削. 只对待审项有意义, 已处理的项返回 409.
    """
    review = await repo.get_facet_dedup_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    if review.status is not FacetDedupStatus.PENDING:
        raise HTTPException(status_code=409, detail="该项已处理, 被并掉的写法已没有影片")
    result: dict[str, FacetNameSourcesItem] = {}
    for name in review.names:
        found = await repo.facet_name_sources(review.kind, name, limit=limit)
        result[name] = FacetNameSourcesItem(
            total=found.total,
            sources=found.sources,
            inferred_sources=found.inferred_sources,
            films=[FacetNameFilmItem(**film.model_dump()) for film in found.films],
        )
    return FacetDedupSourcesResponse(names=result)


@router.post("/{review_id}/merge")
async def merge_facet_dedup_review(
    review_id: int, req: FacetDedupMergeRequest, repo: RepoDep, config: ConfigDep
) -> FacetDedupActionResponse:
    """把这一组写法并成 ``canonical`` (组内某个写法, 或自填新名); 开了 NFO 同步时提交同步任务.

    ``names`` 只合并组里的一部分时至少要两个; 新名字落在影片最多的那个实体上并把其余并入.
    标签翻译开着且目标是中文时, 标签的标准名会转成目标字形 (合并写下的别名不会是「中文 → 日文」).
    已处理的项返回 409; 组里的实体已被别处合并掉、不够合并时也返回 409, 请重新查重.
    """
    return await _merge_review(review_id, req, repo, config)


async def _merge_review(
    review_id: int, req: FacetDedupMergeRequest, repo: RepoDep, config: ConfigDep, *, batch: str | None = None
) -> FacetDedupActionResponse:
    """(fork) ``batch``: 批量确认时这一批合并的修改记录批次号."""
    if req.reorganize:  # (fork, Q505)
        refuse_unattended_organize()
    review = await repo.get_facet_dedup_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    if review.status is not FacetDedupStatus.PENDING:
        raise HTTPException(status_code=409, detail="该项已处理")
    unverified = _UNVERIFIED_SITE.get(review.source)
    if unverified is not None and not req.confirm_unverified:
        raise HTTPException(
            status_code=409,
            detail=f"这条建议来自 {unverified} 别名, 未经其他来源核实; 确认后带 confirm_unverified 再合并",
        )
    canonical = req.canonical.strip()
    if not canonical:
        raise HTTPException(status_code=422, detail="标准名不能为空")
    names = list(dict.fromkeys(req.names)) if req.names is not None else list(review.names)
    if not set(names) <= set(review.names) or len(names) < 2:
        raise HTTPException(status_code=422, detail="要合并的写法必须是这一组里的至少两个")
    if review.kind == FacetKind.TAG and any(is_vr_tag(name) for name in names) and not is_vr_tag(canonical):
        raise HTTPException(status_code=422, detail="这一组里有 VR 的固定写法, 标准名必须选它")
    glyph_target = config.hot.tag_glyph_target()
    if review.kind == FacetKind.TAG and glyph_target is not None and not is_vr_tag(canonical):
        if has_kana(canonical) and any(not has_kana(name) for name in names):
            raise HTTPException(status_code=400, detail="这一组里有不含假名的写法, 标准名不能是含假名的写法")
        canonical = to_target_glyphs(canonical, glyph_target)
    _BRIEF_CACHES.pop(repo, None)
    try:
        # 演员的合并一律存档, 撤销时才能按存档还原双方.
        merged = await repo.merge_facet_group(
            review.kind,
            names,
            canonical,
            review=review_id,
            archive_actors=review.kind == FacetKind.ACTOR,
            record=True,
            record_batch=batch,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    _BRIEF_CACHES.pop(repo, None)
    if merged is None:
        raise HTTPException(status_code=409, detail="这一组的名字已经变了, 请重新查找重复")
    await follow_tag_translations(repo, review.kind, merged.change, review_id=review_id, mark_manual=False)
    task_ids = await submit_change_sync(repo, config, review.kind, merged.change, reorganize=req.reorganize)
    logger.info("facet dedup merged", review_id=review_id, kind=review.kind, canonical=canonical, sync_tasks=task_ids)
    return FacetDedupActionResponse(review=_item(merged.review), sync_task_ids=task_ids)


@router.post("/manual-merge")
async def manual_merge_facets(
    req: FacetDedupManualMergeRequest, repo: RepoDep, config: ConfigDep
) -> FacetDedupActionResponse:
    """(fork) 人工确认的一组写法直接合并, 留一条 ``source=manual`` 的已合并记录 (依据在 ``reason``, 可撤销).

    与按待审项合并走同一条路径 (演员一律存档); 记录里的逐片改写也让之后重刮时这些片仍归合并成的演员
    (``db/repos/actor_merge_memory.py``). 组里现存的实体不足两个时 409.
    """
    if req.reorganize:  # (fork, Q505)
        refuse_unattended_organize()
    names = list(dict.fromkeys(n.strip() for n in req.names if n.strip()))
    canonical = req.canonical.strip()
    if len(names) < 2 or not canonical:
        raise HTTPException(status_code=422, detail="至少要两个写法, 标准名不能为空")
    draft = FacetGroupDraft(
        kind=req.kind,
        names=names,
        suggested_canonical=canonical,
        reason=req.reason.strip(),
        source=FacetDedupSource.MANUAL,
    )
    _BRIEF_CACHES.pop(repo, None)
    merged = await repo.merge_facet_group(
        req.kind,
        names,
        canonical,
        review=(draft, FacetDedupStatus.MERGED),
        archive_actors=req.kind == FacetKind.ACTOR,
        record=True,
    )
    _BRIEF_CACHES.pop(repo, None)
    if merged is None:
        raise HTTPException(status_code=409, detail="这一组里现存的实体不足两个, 无法合并")
    await follow_tag_translations(repo, req.kind, merged.change, review_id=merged.review.id, mark_manual=False)
    task_ids = await submit_change_sync(repo, config, req.kind, merged.change, reorganize=req.reorganize)
    logger.info("facet manual merged", kind=req.kind, canonical=canonical, names=names, sync_tasks=task_ids)
    return FacetDedupActionResponse(review=_item(merged.review), sync_task_ids=task_ids)


@router.post("/{review_id}/reject")
async def reject_facet_dedup_review(
    review_id: int, req: FacetDedupRejectRequest, repo: RepoDep
) -> FacetDedupActionResponse:
    """记为「不是同一个」: 以后查重不再提出这一组 (及其子集). 已处理的项返回 409."""
    _BRIEF_CACHES.pop(repo, None)
    try:
        review = await repo.reject_facet_dedup(review_id, names=req.names)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    return FacetDedupActionResponse(review=_item(review), sync_task_ids=[])


@router.post("/{review_id}/undo")
async def undo_facet_dedup_review(
    review_id: int,
    repo: RepoDep,
    config: ConfigDep,
    sync_nfo: Annotated[bool, Query(description="是否排 NFO 同步任务把改回的名字写回 NFO; 关掉时只改库")] = True,
) -> FacetDedupActionResponse:
    """撤销已合并的一组: 名字仍是标准名的影片改回合并前, 合并写下的别名规则还原, 并同步改回 NFO.

    ``sync_nfo=false`` 只改库、不排 NFO 同步 (不写库目录), 等以后整理或导入时再统一写.

    收藏和演员的人物资料没有记录, 不还原. 只有「已合并」「已自动合并」可以撤销; 合并后相关规则又被改过时
    无法自动撤销. 两种情况都返回 409 并带原因.
    """
    existing = await repo.get_facet_dedup_review(review_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    _BRIEF_CACHES.pop(repo, None)
    try:
        undone = await repo.undo_facet_group(review_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if undone is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    task_ids = (
        await submit_nfo_sync(repo, config, reverse_sync_payloads(existing.kind, undone.restored)) if sync_nfo else []
    )
    logger.info(
        "facet dedup undone",
        review_id=review_id,
        restored=len(undone.restored),
        sync_nfo=sync_nfo,
        sync_tasks=task_ids,
    )
    return FacetDedupActionResponse(
        review=_item(undone.review),
        sync_task_ids=task_ids,
        skipped=undone.skipped,
        restored=len(undone.restored),
        skipped_fields=undone.skipped_fields,
        skipped_groups=undone.skipped_groups,
        name_conflicts=undone.name_conflicts,
    )
