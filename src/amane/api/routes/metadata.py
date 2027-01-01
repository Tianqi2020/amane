import asyncio  # (fork)
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self, cast

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile  # (fork)
from pydantic import TypeAdapter

from ...aggregate import compute_merge_updates
from ...aggregate.edition_decision import EditionFacts, EditionTolerance, unmatched_minutes  # (fork)
from ...db.completeness import CompletenessState, actors_unknown, downloaded_items, resource_keys
from ...db.completeness import evaluate as completeness_states
from ...db.discard import DiscardedCountMismatch, DiscardRecord, PackFile
from ...db.embeddings import EmbeddingKind
from ...db.models import (  # (fork)
    MediaFile,
    Metadata,
    MetadataSortField,
    SavedQueryEntity,
    SortOrder,
    TaskGroupKind,
    TaskStatus,
    TaskType,
)
from ...db.repo_types import MANUAL_FIELD_SOURCE, WriteMode, check_user_rating
from ...db.repos.media import file_phase_of
from ...enums import CompletenessItem, MetadataField  # (fork)
from ...handlers import (
    DiscardDataPackPayload,
    DiscardMovieNfoPayload,
    DiscardPayload,
    DiscardRestorePayload,
    ScrapePart,
    ScrapePayload,
)
from ...handlers.scrape import pick_bound_file
from ...javlibrary_sync.codes import number_key
from ...library.discard import ArchiveCheck, ArchiveState, DiscardError, RootProbe, check_archive, check_archive_root
from ...library.rar import RarError, locate_rar
from ...media import manual_crop_image
from ...media.content_check import ImageRejected
from ...media.cover_orient import crop_source
from ...media.discard_data import (
    DeleteStores,
    DiscardedDeleteUnavailable,
    delete_discarded_data,
    discarded_films,
    ids_digest,
)
from ...media.discard_internal import pending_internal_packs, restore_pending_internal
from ...media.pipeline import crop_poster_from_cover
from ...media.resource_store import ResourceStore
from ...media.user_import import import_upload
from ...parsing import FilePhaseSummary as ParsedFilePhase
from ...parsing import summarize_file_phases
from ...release_version.detect import usable_snapshots  # (fork)
from ...release_version.service import load_file_facts  # (fork)
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...semantic import SemanticUnavailable
from ...undo import new_batch
from ...utils.collections import unique_ids
from ...utils.dates import normalize_calendar_date
from ...utils.model import to_resp
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    CommentResponse,
    CompletenessEntry,  # (fork)
    CompletenessStatsItem,
    CompletenessStatsResponse,
    CropPosterRequest,
    DiscardArchiveStatus,  # (fork)
    DiscardBatchSkipped,
    DiscardedDataDeleteRequest,
    DiscardedDataDeleteResponse,
    DiscardedDataSummaryResponse,
    DiscardInternalRestoreResponse,
    DiscardPackStatus,
    DiscardRestoreMode,
    DiscardSkipReason,
    FilePhaseSummary,
    ImageImportResponse,  # (fork)
    MergeRequest,
    MetadataBatchAction,
    MetadataBatchRequest,
    MetadataBatchResponse,
    MetadataBatchScrapeRequest,
    MetadataBatchScrapeResponse,
    MetadataCostarRevokeRequest,  # (fork)
    MetadataCostarsResponse,
    MetadataDetailResponse,
    MetadataDiscardArchivesResponse,  # (fork)
    MetadataDiscardBatchItem,
    MetadataDiscardBatchRequest,
    MetadataDiscardBatchResponse,
    MetadataDiscardRequest,
    MetadataDiscardRestoreBatchRequest,
    MetadataDiscardRestoreBatchResponse,
    MetadataDiscardRestoreRequest,
    MetadataDiscardTaskResponse,
    MetadataListItem,
    MetadataListResponse,
    MetadataLocksRequest,
    MetadataMergeEntriesRequest,
    MetadataResponse,
    MetadataUserTagsRequest,
    MetadataUserTagsResponse,
    PartialMetadata,
    SemanticHitInfo,
    UserTagResponse,
    to_media_file_response,
)
from ..models.performer_flag import PerformerFlagInfo  # (fork)
from ..support.compilations import compilation_badges  # (fork)
from ..support.config_history import config_lock
from ..support.costars import costar_item, lineage_changes
from ..support.feature_tags import favorite_id_subquery, favorited_ids, intersect_id_subqueries
from ..support.metadata_filters import MetadataFilters, parse_metadata_filters, require_known_definition
from ..support.performer_flag import flag_info  # (fork)
from ..support.search_text import SearchText
from ..support.site_dedupe import recent_ok_indexes
from ..support.undo_header import offer_undo
from ..support.wanted import wanted_and_owned, wanted_id_subquery
from .saved_queries import resolve_saved_query_id_subquery

if TYPE_CHECKING:
    from ...app.runtime import AppRuntime  # (fork)
    from ...db.repo_types import MetadataFields
    from ...db.repository import Repository  # (fork)

logger = structlog.get_logger()

router = APIRouter(prefix="/metadata", tags=["metadata"])


async def build_metadata_responses(
    repo: RepoDep,
    items: Sequence[Metadata],
    *,
    config: ConfigDep,
    include_silent_flags: bool = False,  # (fork)
) -> list[MetadataListItem]:
    """列表与语义检索共用: 补 file_count / file_phase 聚合与收藏态; 列表项不含 raw / field_sources."""
    summaries = await repo.summarize_media_by_metadata(items)
    favorites = await favorited_ids(repo, config.hot, [m.id for m in items if m.id is not None])
    flags = await repo.movie_performer_flags([m.id for m in items if m.id is not None])  # (fork)
    badges = await compilation_badges(repo, items)  # (fork)
    obtained = await _ObtainedImages.load(repo, config, items)  # (fork)
    with_video = {mid for mid, summary in summaries.items() if summary.file_count}  # (fork)
    wanted, owned = await wanted_and_owned(repo, items, with_video)  # (fork)
    responses: list[MetadataListItem] = []
    for m in items:
        summary = summaries.get(m.id) if m.id is not None else None
        missing, missing_source_none = _completeness_marks(m, config.hot.completeness.required, obtained)  # (fork)
        response = to_resp(MetadataListItem, m).model_copy(
            update={
                "is_favorite": m.id is not None and m.id in favorites,
                "is_wanted": m.id in wanted,  # (fork)
                "is_owned": m.id in owned,  # (fork)
                "missing": missing,
                "missing_source_none": missing_source_none,
                "actors_unknown": actors_unknown(m),  # (fork)
                "performer_flag": flag_info(flags[m.id], include_silent=include_silent_flags)
                if m.id in flags
                else None,  # (fork)
                "compilation": badges.get(m.id or 0),  # (fork)
            }
        )
        if summary is not None:
            response = response.model_copy(
                update={
                    "file_count": summary.file_count,
                    "file_phase": _file_phase_resp(summary.phase),
                }
            )
        responses.append(response)
    return responses


async def _performer_flag_of(repo: RepoDep, metadata_id: int) -> PerformerFlagInfo | None:  # (fork)
    flag = (await repo.movie_performer_flags([metadata_id])).get(metadata_id)
    return flag_info(flag) if flag is not None else None


@dataclass(frozen=True)
class _ObtainedImages:
    """(fork) 完整度判定要另查的: 开着下载的图片项, 这批影片的图片地址里真下到的资源键, 各片还有站没答复过的缺项."""

    downloaded: frozenset[CompletenessItem]
    usable: frozenset[str]
    unchecked: Mapping[int, frozenset[CompletenessItem]]
    dead: Mapping[int, frozenset[CompletenessItem]]  # (fork) 来源给的地址都不能用, 记为暂时找不到的项

    @classmethod
    async def load(cls, repo: RepoDep, config: ConfigDep, items: Sequence[Metadata]) -> Self:
        downloaded = downloaded_items(config.hot.scraping.download_resources)
        keys = {key for m in items for key in resource_keys(m, downloaded)}
        return cls(
            downloaded,
            frozenset(await repo.usable_resource_keys(keys)) if keys else frozenset(),
            await repo.unchecked_items([m.id for m in items if m.id is not None]),
            await repo.dead_url_items([m.id for m in items if m.id is not None]),
        )

    def states(self, meta: Metadata) -> dict[CompletenessItem, CompletenessState]:
        unchecked = self.unchecked.get(meta.id, frozenset()) if meta.id is not None else frozenset()
        dead = self.dead.get(meta.id, frozenset()) if meta.id is not None else frozenset()
        return completeness_states(meta, downloaded=self.downloaded, usable=self.usable, unchecked=unchecked, dead=dead)


def _completeness_marks(
    meta: Metadata, required: Sequence[CompletenessItem], obtained: _ObtainedImages
) -> tuple[list[CompletenessItem], list[CompletenessItem]]:
    """必需项里缺的项, 以及其中来源本来就没有的项."""
    states = obtained.states(meta)
    missing = [item for item in required if states[item] is not CompletenessState.PRESENT]
    return missing, [item for item in missing if states[item] is CompletenessState.SOURCE_NONE]


def _file_phase_resp(summary: ParsedFilePhase) -> FilePhaseSummary:
    return FilePhaseSummary(
        has_subtitle=summary.has_subtitle,
        censored=summary.censored,
        uncensored=summary.uncensored,
        mosaics=list(summary.mosaics),
        definition=summary.definition,
    )


@router.get("/schema")
async def get_metadata_schema() -> dict:
    return TypeAdapter(PartialMetadata).json_schema()


@router.get("/completeness")  # (fork)
async def get_completeness_stats(repo: RepoDep, config: ConfigDep) -> CompletenessStatsResponse:
    """每个检查项缺多少部; 口径是全库 (不含已弃置), 不随列表筛选变化."""
    total, stats = await repo.completeness_stats(downloaded_items(config.hot.scraping.download_resources))
    required = set(config.hot.completeness.required)
    return CompletenessStatsResponse(
        total=total,
        items=[
            CompletenessStatsItem(item=item, required=item in required, missing=missing, source_none=source_none)
            for item, (missing, source_none) in stats.items()
        ],
    )


@router.get("")
async def list_metadata(
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    filters: Annotated[MetadataFilters, Depends(parse_metadata_filters)],
    search: Annotated[SearchText, Query()] = None,  # (fork)
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    sort_by: Annotated[MetadataSortField, Query(description="Sort field")] = MetadataSortField.UPDATED_AT,
    order: Annotated[SortOrder, Query(description="Sort order")] = SortOrder.DESC,
    semantic_query: Annotated[
        str | None, Query(min_length=1, max_length=200, description="按画面描述排序; 提供时忽略 sort_by / order")
    ] = None,
    semantic_kind: Annotated[Literal["all", "cover", "still"], Query(description="参与语义排序的图片来源")] = "all",
    seed: Annotated[
        int | None,
        Query(ge=0, le=0xFFFFFFFF, description="sort_by=random 时的随机种子, 32 位无符号; 该排序必须提供"),
    ] = None,
) -> MetadataListResponse:
    definition = require_known_definition(filters.definition)
    required = config.hot.completeness.required  # (fork)
    id_subquery_sql = None
    if filters.saved_query_id is not None:
        id_subquery_sql = await resolve_saved_query_id_subquery(repo, filters.saved_query_id, SavedQueryEntity.METADATA)
    if filters.favorite:  # (fork) 只看收藏
        id_subquery_sql = intersect_id_subqueries(
            id_subquery_sql, await favorite_id_subquery(repo, config.hot, "metadata")
        )
    if filters.wanted:  # (fork) 只看想要
        id_subquery_sql = intersect_id_subqueries(id_subquery_sql, await wanted_id_subquery(repo))
    if semantic_query is not None:
        return await _semantic_list(
            runtime=runtime,
            repo=repo,
            config=config,
            filters=filters,
            search=search,
            semantic_query=semantic_query,
            semantic_kind=semantic_kind,
            definition=definition,
            id_subquery_sql=id_subquery_sql,
            offset=offset,
            limit=limit,
        )
    # 随机顺序必须由调用方给种子: 每次都换种子会让翻页与滚动加载重复取到同一条.
    # 语义参数出现时排序被接管, 种子即使缺失也不构成错误.
    if sort_by is MetadataSortField.RANDOM and seed is None:
        raise HTTPException(status_code=422, detail="sort_by=random 时必须提供 seed")
    items, total = await repo.list_metadata(
        keyword=search,
        offset=offset,
        limit=limit,
        sort_by=sort_by,
        order=order,
        actor_ids=filters.actor_id,
        director_ids=filters.director_id,
        tag_ids=filters.tag_id,
        studio_ids=filters.studio_id,
        publisher_ids=filters.publisher_id,
        series_ids=filters.series_id,
        user_tag_ids=filters.user_tag_id,
        match_any=filters.match_any,
        library_ids=filters.library_id,
        has_files=filters.has_files,
        has_subtitle=filters.has_subtitle,
        discarded=filters.effective_discarded(search),  # (fork)
        vr=filters.vr,
        mosaic=filters.mosaic,
        uncensored=filters.uncensored,
        definition=definition,
        content_type=filters.content_type,
        id_subquery_sql=id_subquery_sql,
        random_seed=seed,
        missing_items=filters.missing or (),
        missing_unscraped=filters.missing_unscraped,
        missing_downloaded=downloaded_items(config.hot.scraping.download_resources),  # (fork)
        missing_required=required if filters.missing_required else (),  # (fork)
        source_none_items=required if filters.required_source_none else (),  # (fork)
        performer_flag=filters.performer_flag,  # (fork)
        compilation=filters.compilation,  # (fork)
        plot_translation=filters.plot_translation,  # (fork)
    )
    return MetadataListResponse(
        items=await build_metadata_responses(
            repo,
            items,
            config=config,
            include_silent_flags=filters.performer_flag is not None,  # (fork)
        ),
        total=total,
    )


async def _semantic_list(
    *,
    runtime: RuntimeDep,
    repo: RepoDep,
    config: ConfigDep,
    filters: MetadataFilters,
    search: str | None,
    semantic_query: str,
    semantic_kind: Literal["all", "cover", "still"],
    definition: str | None,
    id_subquery_sql: str | None,
    offset: int,
    limit: int,
) -> MetadataListResponse:
    """语义参数出现时接管排序: 候选集来自同一套筛选, 返回结构与普通列表一致."""
    service = runtime.semantic
    if service is None or not service.enabled:
        raise HTTPException(status_code=503, detail="语义检索未启用")
    allowed_ids = None
    if filters.active or search:
        required = config.hot.completeness.required  # (fork)
        allowed_ids = await repo.list_metadata_ids(
            keyword=search,
            actor_ids=filters.actor_id,
            director_ids=filters.director_id,
            tag_ids=filters.tag_id,
            studio_ids=filters.studio_id,
            publisher_ids=filters.publisher_id,
            series_ids=filters.series_id,
            user_tag_ids=filters.user_tag_id,
            match_any=filters.match_any,
            library_ids=filters.library_id,
            has_files=filters.has_files,
            has_subtitle=filters.has_subtitle,
            discarded=filters.effective_discarded(search, semantic_query),  # (fork)
            vr=filters.vr,
            mosaic=filters.mosaic,
            uncensored=filters.uncensored,
            definition=definition,
            content_type=filters.content_type,
            id_subquery_sql=id_subquery_sql,
            missing_items=filters.missing or (),
            missing_unscraped=filters.missing_unscraped,
            missing_downloaded=downloaded_items(config.hot.scraping.download_resources),  # (fork)
            missing_required=required if filters.missing_required else (),  # (fork)
            source_none_items=required if filters.required_source_none else (),  # (fork)
            performer_flag=filters.performer_flag,  # (fork)
            compilation=filters.compilation,  # (fork)
            plot_translation=filters.plot_translation,  # (fork)
        )
    kind = None if semantic_kind == "all" else EmbeddingKind(semantic_kind)
    try:
        hits = await service.search(semantic_query, limit, kind, allowed_ids, offset)
        total = await service.count(kind, allowed_ids)
    except SemanticUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not hits:
        return MetadataListResponse(items=[], total=total)
    ids = [hit.metadata_id for hit in hits]
    items, _ = await repo.list_metadata(ids=ids, limit=len(ids))
    by_id = {item.id: item for item in items}
    ordered = [by_id[hit.metadata_id] for hit in hits if hit.metadata_id in by_id]
    responses = {
        response.id: response
        for response in await build_metadata_responses(
            repo,
            ordered,
            config=config,
            include_silent_flags=filters.performer_flag is not None,  # (fork)
        )
    }
    return MetadataListResponse(
        items=[responses[hit.metadata_id] for hit in hits if hit.metadata_id in responses],
        total=total,
        semantic_hits=[
            SemanticHitInfo(
                id=hit.metadata_id,
                kind=hit.kind,
                resource_url=hit.resource_url,
                similarity=hit.score,
            )
            for hit in hits
            if hit.metadata_id in responses
        ],
    )


@router.post("/batch")
async def batch_metadata(  # (fork)
    req: MetadataBatchRequest, repo: RepoDep, config: ConfigDep, response: Response
) -> MetadataBatchResponse:
    """对一批影片执行同一动作; 单个事务; 不存在的 id 计入 missing 而不报 404.

    收藏写入配置 ``feature_tags.favorite`` 名的用户标签, 由服务端现解析名称, 调用方不读配置.
    删除的级联行为与单条删除一致.
    """
    ids = unique_ids(req.ids)
    skipped = len(req.ids) - len(ids)
    batch = new_batch()  # (fork)
    match req.action:
        case MetadataBatchAction.FAVORITE | MetadataBatchAction.UNFAVORITE:
            result = await repo.apply_feature_user_tag(
                ids,
                name=config.hot.feature_tags.favorite,
                action="attach" if req.action == MetadataBatchAction.FAVORITE else "detach",
                batch=batch,  # (fork)
            )
            logger.info(
                "metadata batch favorite",
                action=req.action,
                changed=result.changed,
                unchanged=result.unchanged,
                missing=result.missing,
                skipped=skipped,
            )
            offer_undo(response, batch, result.changed)  # (fork)
            return MetadataBatchResponse(
                changed=result.changed,
                unchanged=result.unchanged,
                missing=result.missing,
                skipped=skipped,
            )
        case MetadataBatchAction.DELETE:
            deleted, missing = await repo.batch_delete_metadata(ids)
            logger.info("metadata batch deleted", deleted=deleted, missing=missing, skipped=skipped)
            return MetadataBatchResponse(deleted=deleted, missing=missing, skipped=skipped)


@router.post("/batch/scrape", status_code=202)
async def batch_scrape_metadata(req: MetadataBatchScrapeRequest, repo: RepoDep) -> MetadataBatchScrapeResponse:
    """以各自 number 重新刮削; 重复 id 去重后只提交一次."""
    ids = unique_ids(req.ids)
    metadata_by_id = {meta.id: meta for meta in await repo.get_metadata_by_ids(ids) if meta.id is not None}
    missing = 0
    payloads: list[ScrapePayload] = []
    # (fork)
    # 旧 NFO 只能经文件找到 (载荷不带 media_file_id 就读不到, reimport_reset 会什么也不做): 开了重导的改带条目已绑定的文件,
    # 选法同按条目重刮 (优先能读出时长的); 同时强制读旧 NFO (不依赖 auto_on_scrape), 并且不排整理: 整理只由用户本人发起.
    bound_file: dict[int, int] = {}
    if req.reimport_reset:
        by_metadata: dict[int, list[MediaFile]] = {}
        for media in await repo.list_media_files(metadata_ids=list(metadata_by_id), limit=None):
            if media.metadata_id is not None:
                by_metadata.setdefault(media.metadata_id, []).append(media)
        for mid, files in by_metadata.items():
            picked = await pick_bound_file(repo, files)
            if picked is not None and picked.id is not None:
                bound_file[mid] = picked.id
    for metadata_id in ids:
        metadata = metadata_by_id.get(metadata_id)
        if metadata is None:
            missing += 1
            continue
        payloads.append(
            ScrapePayload(
                number=metadata.number,
                content_type=req.content_type if req.content_type is not None else metadata.content_type,
                use_cache=req.use_cache,
                variant=metadata.variant,
                media_file_id=bound_file.get(metadata_id),
                legacy_nfo=metadata_id in bound_file,
                no_organize=req.no_organize or req.reimport_reset,
                reimport_reset=req.reimport_reset,
                reimport_fields=list(req.reimport_fields) if req.reimport_reset else [],
                parts=set(req.parts),  # (fork)
                only_sites=list(req.only_sites),
                fresh_sites=list(req.fresh_sites),
                recheck_misses=True,  # (fork) 用户手动重刮: 不沿用「查无」记忆
                refetch_images=ScrapePart.images in req.parts,  # (fork)
            )
        )
    # (fork) 只补某一站: 该站该号最近已成功取到的不再重复提交.
    already = await recent_ok_indexes(repo, payloads)
    payloads = [p for i, p in enumerate(payloads) if i not in already]
    # 批量提交动辄数百条, 逐条提交会重复付出事务开销
    group = (  # (fork)
        await repo.create_task_group(
            TaskGroupKind.BATCH_SUBMIT, "", {"source": "metadata_batch_scrape", "submissions": len(payloads)}
        )
        if payloads
        else None
    )
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads, group_id=group.id if group else None)
    task_ids = [task.id for task in tasks if task.id is not None]
    skipped = len(req.ids) - len(ids) + len(already)  # (fork)
    logger.info("metadata batch scrape submitted", submitted=len(task_ids), missing=missing, skipped=skipped)
    return MetadataBatchScrapeResponse(submitted=len(task_ids), missing=missing, skipped=skipped, task_ids=task_ids)


@router.post("/batch/user-tags")
async def batch_metadata_user_tags(
    req: MetadataUserTagsRequest, repo: RepoDep, response: Response
) -> MetadataUserTagsResponse:
    """把一组用户标签应用到一组影片; 未知标签 id 返回 404, 不存在的影片 id 计入 missing."""
    ids = unique_ids(req.ids)
    batch = new_batch()  # (fork)
    try:
        result = await repo.apply_metadata_user_tags(ids, req.user_tag_ids, action=req.action, batch=batch)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    skipped = len(req.ids) - len(ids)
    logger.info(
        "metadata user tags applied",
        action=req.action,
        changed=result.changed,
        unchanged=result.unchanged,
        missing=result.missing,
        skipped=skipped,
    )
    offer_undo(response, batch, result.changed)  # (fork)
    return MetadataUserTagsResponse(
        changed=result.changed, unchanged=result.unchanged, missing=result.missing, skipped=skipped
    )


@router.post("/merge-entries")
async def merge_metadata_entries(req: MetadataMergeEntriesRequest, repo: RepoDep) -> MetadataResponse:
    """把来源条目的 raw 快照补入目标并删除来源: 目标字段不变, 关联记录迁入目标.

    ``rescrape`` 要求合并提交后再按目标番号入队 SCRAPE: 只有 raw 已落库, 复用快照的聚合
    才能按当前优先级重建字段与站点级字典.
    """
    try:
        metadata = await repo.merge_metadata_entries(req.target_id, req.source_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    rescrape_task_id: int | None = None
    if req.rescrape:
        task = await repo.create_task(
            TaskType.SCRAPE,
            # (fork)
            ScrapePayload(number=metadata.number, content_type=metadata.content_type, variant=metadata.variant),
        )
        rescrape_task_id = task.id
    logger.info(
        "metadata entries merged",
        target_id=req.target_id,
        source_ids=req.source_ids,
        rescrape_task_id=rescrape_task_id,
    )
    return to_resp(MetadataResponse, metadata)


async def _trailer_local_url(store: ResourceStore, metadata: Metadata) -> str | None:  # (fork)
    """候选预告片里第一个已在本地资源库的, 按站内资源地址给出; 播放走本地, 不再依赖外网与出口."""
    for url in metadata.trailer_urls:
        if await store.resolve(url) is not None:
            return f"/api/resources/{ResourceStore.url_hash(url)}"
    return None


@router.get("/{metadata_id}")
async def get_metadata(  # (fork)
    metadata_id: int, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> MetadataDetailResponse:
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    # 关联文件 / 用户 tag / 评论 / 分类 id
    files = await repo.get_media_by_metadata_id(metadata_id)
    favorites = await favorited_ids(repo, config.hot, [metadata_id])
    user_tags = await repo.list_metadata_user_tags(metadata_id)
    comments = await repo.list_comments(metadata_id)
    (
        actor_ids,
        actor_genders,
        director_ids,
        tag_ids,
        studio_id,
        publisher_id,
        series_id,
    ) = await repo.resolve_metadata_facet_ids(metadata)
    required = config.hot.completeness.required
    obtained = await _ObtainedImages.load(repo, config, [metadata])  # (fork)
    states = obtained.states(metadata)
    missing, missing_source_none = _completeness_marks(metadata, required, obtained)
    unknown = actors_unknown(metadata)  # (fork)
    facts = await load_file_facts(repo, metadata_id)  # (fork)
    wanted, owned = await wanted_and_owned(repo, [metadata], {metadata_id} if files else set())  # (fork)
    return MetadataDetailResponse(
        edition_gap_minutes=unmatched_minutes(
            usable_snapshots(metadata.raw or {}),
            EditionFacts(
                seconds=facts.seconds,
                height=facts.height,
                name=facts.name,
                tolerance=EditionTolerance.from_settings(config.hot.video_info),
            ),
        ),
        internal_restore_pending=metadata.discarded_at is None and bool(await pending_internal_packs(repo, metadata)),
        completeness=[
            CompletenessEntry(
                item=item,
                state=state,
                required=item in required,
                reason=unknown if item is CompletenessItem.ACTORS else None,
            )
            for item, state in states.items()
        ],
        trailer_local_url=await _trailer_local_url(runtime.resource_store, metadata),
        poster_crop_source=await crop_source(runtime.resource_store, metadata.poster_urls, metadata.thumb_urls),
        metadata=to_resp(MetadataResponse, metadata).model_copy(
            update={
                "missing": missing,  # (fork)
                "missing_source_none": missing_source_none,
                "actors_unknown": unknown,
                "file_count": len(files),
                "file_phase": _file_phase_resp(
                    summarize_file_phases((file_phase_of(f) for f in files), metadata.content_type)
                ),
                "is_favorite": metadata_id in favorites,
                "is_wanted": metadata_id in wanted,  # (fork)
                "is_owned": metadata_id in owned,  # (fork)
                "performer_flag": await _performer_flag_of(repo, metadata_id),  # (fork)
                "compilation": (await compilation_badges(repo, [metadata])).get(metadata_id),  # (fork)
            }
        ),
        files=[to_media_file_response(f, metadata.content_type) for f in files],
        user_tags=[to_resp(UserTagResponse, t) for t in user_tags],
        comments=[to_resp(CommentResponse, c) for c in comments],
        actor_ids=actor_ids,
        actor_genders=actor_genders,
        director_ids=director_ids,
        tag_ids=tag_ids,
        studio_id=studio_id,
        publisher_id=publisher_id,
        series_id=series_id,
        contained_in=await repo.compilation_container_count(metadata_id),  # (fork)
        contains=await repo.compilation_source_count(metadata_id),  # (fork)
    )


@router.patch("/{metadata_id}")
async def update_metadata(metadata_id: int, req: PartialMetadata, repo: RepoDep) -> MetadataResponse:
    # exclude_unset 区分省略键与显式 null; 三态见 docs/dev/data-model.md.
    updates = cast("MetadataFields", req.model_dump(exclude_unset=True))
    if not updates:
        raise HTTPException(status_code=422, detail="没有需要修改的字段")
    if "release" in updates and updates["release"] is not None:
        raw_release = updates["release"]
        if isinstance(raw_release, str):
            normalized = normalize_calendar_date(raw_release)
            if normalized is None:
                raise HTTPException(status_code=422, detail="发行日期必须为 YYYY-MM-DD")
            updates["release"] = normalized
        else:
            raise HTTPException(status_code=422, detail="发行日期必须为 YYYY-MM-DD")
    try:  # (fork)
        check_user_rating(updates.get("user_rating"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    metadata = await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, **updates)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info("metadata updated", metadata_id=metadata_id, fields=list(updates.keys()))
    return to_resp(MetadataResponse, metadata)


@router.put("/{metadata_id}/locks")
async def set_metadata_locks(metadata_id: int, req: MetadataLocksRequest, repo: RepoDep) -> MetadataResponse:
    """整体替换锁定字段集合."""
    metadata = await repo.set_metadata_locks(metadata_id, req.fields, mark_user=req.mark_user)  # (fork)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info("metadata locks updated", metadata_id=metadata_id, fields=[str(field) for field in req.fields])
    return to_resp(MetadataResponse, metadata)


_DISCARD_BUSY_TYPES = (
    TaskType.DISCARD,
    TaskType.DISCARD_RESTORE,
    TaskType.DISCARD_DATA_PACK,
    TaskType.TEST_MODE_UNDO,
)


async def _refuse_if_discard_busy(repo: Repository, film_ids: set[int]) -> None:
    """(fork) 这些片有排队或运行中的弃置 / 撤销任务, 或有补写 / 测试撤回任务时 409: 删除和它们并发会丢数据."""
    tasks = await repo.find_tasks(statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=_DISCARD_BUSY_TYPES)
    for task in tasks:
        if task.type in (TaskType.DISCARD, TaskType.DISCARD_RESTORE):
            if (task.payload or {}).get("metadata_id") in film_ids:
                raise HTTPException(status_code=409, detail="这部片有弃置或撤销任务在排队或运行, 请等它结束")
        else:
            raise HTTPException(
                status_code=409, detail="有补写弃置包或测试模式撤回任务在排队或运行, 请等它结束或在任务页取消"
            )


def _delete_stores(runtime: AppRuntime) -> DeleteStores:
    return DeleteStores(lineage=runtime.lineage_store, sources=runtime.sources_store)


@router.get("/discarded-data/summary")
async def discarded_data_summary(repo: RepoDep) -> DiscardedDataSummaryResponse:
    """(fork) 删除全部前的确认信息: 弃置片数量与它们 id 的摘要 (请求里原样带回)."""
    films = await discarded_films(repo)
    return DiscardedDataSummaryResponse(count=len(films), ids_digest=ids_digest(m.id or 0 for m in films))


@router.delete("/discarded-data")
async def delete_all_discarded_data(
    req: DiscardedDataDeleteRequest, repo: RepoDep, runtime: RuntimeDep
) -> DiscardedDataDeleteResponse:
    """(fork) 删除全部弃置片的项目数据: 主库影片与关联、第二层记录、第一层专属快照与原始页面、数据目录里的缓存文件.

    **不动 NAS / 115 上的任何文件** (视频、字幕、rar、``.data`` / ``.internal``、NFO、图片都留着); 不能恢复
    (本机 ``archive/`` 里留有 jsonl 备份). ``confirm`` 须等于弃置片数量, ``ids_digest`` 须等于摘要接口给的值, 对不上 409.
    这些片有排队 / 运行中的相关任务 409; 第一层或第二层不可写 503; 什么都不删.
    必须声明在 ``/{metadata_id}`` 之前, 否则 ``discarded-data`` 会被当成影片 ID.
    """
    try:
        expected = int(req.confirm.strip())
    except ValueError:
        raise HTTPException(status_code=422, detail="confirm 须是弃置片数量 (整数)") from None
    await _refuse_if_discard_busy(repo, {m.id or 0 for m in await discarded_films(repo)})
    return await _run_delete(repo, runtime, expect_count=expected, expect_digest=req.ids_digest)


async def _run_delete(
    repo: Repository,
    runtime: AppRuntime,
    *,
    metadata_id: int | None = None,
    expect_count: int | None = None,
    expect_digest: str | None = None,
) -> DiscardedDataDeleteResponse:
    try:
        report = await delete_discarded_data(
            repo,
            runtime.resource_store,
            _delete_stores(runtime),
            metadata_id=metadata_id,
            expect_count=expect_count,
            expect_digest=expect_digest,
        )
    except DiscardedCountMismatch as exc:
        raise HTTPException(status_code=409, detail=f"{exc}; 请刷新后重新确认") from exc
    except DiscardedDeleteUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return DiscardedDataDeleteResponse(**asdict(report))


@router.delete("/{metadata_id}/discarded-data")
async def delete_discarded_data_of(metadata_id: int, repo: RepoDep, runtime: RuntimeDep) -> DiscardedDataDeleteResponse:
    """(fork) 删除一部弃置片的项目数据 (范围与不动 NAS / 115 同 ``DELETE /metadata/discarded-data``). 没弃置的片 409, 不存在 404."""
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    if metadata.discarded_at is None:
        raise HTTPException(status_code=409, detail="这部片没有被弃置, 只有弃置片的数据可以单独删除")
    await _refuse_if_discard_busy(repo, {metadata_id})
    response = await _run_delete(repo, runtime, metadata_id=metadata_id)
    if response.deleted == 0:  # 判定之后被撤销弃置或已被删
        raise HTTPException(status_code=409, detail="这部片已不是弃置状态, 没有删除任何数据")
    return response


@router.delete("/{metadata_id}", status_code=204)
async def delete_metadata(metadata_id: int, repo: RepoDep) -> None:
    deleted = await repo.delete_metadata(metadata_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info("metadata deleted", metadata_id=metadata_id)


ImportKind = Literal["thumb", "poster", "extrafanart"]  # (fork)
"""可手动导入的影片图片: 封面 (fanart)、海报、剧照."""


@router.post("/{metadata_id}/images/{kind}")
async def import_metadata_image(
    metadata_id: int,
    kind: ImportKind,
    file: Annotated[UploadFile, File(description="图片文件")],
    repo: RepoDep,
    runtime: RuntimeDep,
) -> ImageImportResponse:
    """手动导入一张图 (本 fork): 存为用户原件, 前插到该类图片并加用户锁; 原有的图保留在后面, 可在界面选回或解锁.

    封面: 海报没有用户锁时按设置从新封面重裁 (``crop_poster_from_cover``, 不加锁, 以后重刮也从这张封面裁).
    剧照: 加在当前首组剧照之后, 首组记为手动来源.
    """
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    try:
        url = await import_upload(runtime.resource_store, file, kind=kind)
    except ImageRejected as e:
        raise HTTPException(status_code=400, detail={"code": e.code, "message": str(e)}) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    recropped: bool | None = None
    note: str | None = None
    if kind == "extrafanart":
        groups = dict(metadata.extrafanart_urls or {})
        first = list(next(iter(groups.values()))) if groups else []
        manual = [u for u in first if u != url] + [url]
        rest = {k: v for i, (k, v) in enumerate(groups.items()) if i > 0 and k != MANUAL_FIELD_SOURCE}
        updated = await repo.update_metadata(
            metadata_id, mode=WriteMode.MANUAL, extrafanart_urls={MANUAL_FIELD_SOURCE: manual, **rest}
        )
    else:
        current = list((metadata.thumb_urls if kind == "thumb" else metadata.poster_urls) or [])
        front = [url, *[u for u in current if u != url]]
        if kind == "thumb":
            updated = await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, thumb_urls=front)
        else:
            updated = await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, poster_urls=front)
        if kind == "thumb" and updated is not None:
            if str(MetadataField.POSTER_URLS) in (updated.locked_fields or []):
                recropped, note = False, "海报已锁定, 没有重裁"
            else:
                poster = await crop_poster_from_cover(
                    url, runtime.resource_store, runtime.web_client, runtime.config.hot, updated.content_type
                )
                recropped = poster is not None
                if poster is not None:
                    posters = [poster, *[u for u in updated.poster_urls if u != poster]]
                    updated = await repo.update_metadata(metadata_id, mode=WriteMode.AUTO, poster_urls=posters)
                else:
                    note = "这张封面不能自动裁出海报 (不是封套扫描图, 或设置里关了裁切), 可手动裁切或另外导入海报"
    if updated is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info("metadata image imported", metadata_id=metadata_id, kind=kind, url=url, poster_recropped=recropped)
    return ImageImportResponse(metadata=to_resp(MetadataResponse, updated), poster_recropped=recropped, note=note)


@router.post("/{metadata_id}/crop-poster")
async def crop_poster_from_thumb(
    metadata_id: int,
    req: CropPosterRequest,
    repo: RepoDep,
    runtime: RuntimeDep,
) -> MetadataResponse:
    """从封面 (thumb) 按像素框裁切海报, 写入派生 Resource 并更新 poster_urls.

    先按 EXIF 转正、再顺时针旋转 ``req.rotation``, 框相对旋转后的图像.
    """
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    if not metadata.thumb_urls:
        raise HTTPException(status_code=400, detail="无封面图可裁切")

    # 按像素框裁切封面, 写入派生 Resource
    thumb_url = await crop_source(runtime.resource_store, metadata.poster_urls, metadata.thumb_urls)  # (fork)
    if thumb_url is None:
        raise HTTPException(status_code=400, detail="无封面图可裁切")
    box = (req.left, req.top, req.right, req.bottom)
    try:
        poster_url = await manual_crop_image(
            thumb_url,
            box,
            runtime.resource_store,
            runtime.web_client,
            runtime.config.hot,
            runtime.config.cold.data_dir,
            subject="封面图",
            rotation=req.rotation,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # 写回 poster_urls
    updated = await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, poster_urls=[poster_url])
    if updated is None:  # (fork) 处理期间影片被删
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info(
        "poster cropped",
        metadata_id=metadata_id,
        box=box,
        rotation=req.rotation,
        poster_url=poster_url,
    )
    return to_resp(MetadataResponse, updated)


@router.post("/{metadata_id}/merge")
async def merge_metadata(metadata_id: int, req: MergeRequest, repo: RepoDep) -> MetadataResponse:
    if not req.selections:
        raise HTTPException(status_code=400, detail="未提供选择项")

    def merged(metadata: Metadata) -> MetadataFields:
        """(fork) 写锁内按现在的 raw 合并 selections."""
        try:
            updates = compute_merge_updates(metadata.raw, metadata.field_sources, req.selections)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        if not updates:
            raise HTTPException(status_code=400, detail="没有有效的选择项")
        return cast("MetadataFields", updates)

    # 写回元数据
    updated = await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, derive=merged)
    if updated is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    logger.info("metadata merged", metadata_id=metadata_id, selections=req.selections)
    return to_resp(MetadataResponse, updated)


_DISCARD_TASK_TYPES = (TaskType.DISCARD, TaskType.DISCARD_RESTORE)
_TASK_ACTIVE_DETAIL = "这部影片已有弃置 / 撤销任务在排队或运行"
_DISCARD_BATCH_MAX_NEW_REASONS = 20


class _Refusal(Exception):
    """弃置 / 撤销里单部影片的拒绝: 单部端点转成 HTTPException (文字逐字不变), 批量端点转成 skipped 条目."""

    def __init__(self, reason: DiscardSkipReason, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail

    def as_http(self) -> HTTPException:
        return HTTPException(status_code=self.status_code, detail=self.detail)

    def as_skipped(self, metadata_id: int) -> DiscardBatchSkipped:
        return DiscardBatchSkipped(metadata_id=metadata_id, reason=self.reason, detail=self.detail)


_NOT_FOUND = _Refusal(DiscardSkipReason.NOT_FOUND, 404, "影片不存在")


async def _active_discard_ids(repo: RepoDep, ids: Sequence[int]) -> set[int]:
    """``ids`` 里正在排队或运行弃置 / 撤销任务的影片 id (只查本批, 不设条数上限)."""
    return await repo.active_exclusive_ids(_DISCARD_TASK_TYPES, "metadata_id", ids)


def _require_not_active(metadata_id: int, active: set[int]) -> None:
    """同一部影片同时只允许一个弃置 / 撤销任务在排队或运行."""
    if metadata_id in active:
        raise _Refusal(DiscardSkipReason.TASK_ACTIVE, 409, _TASK_ACTIVE_DETAIL)


def _require_discardable(metadata: Metadata, media_count: int) -> None:
    """单部与批量弃置共用的逐部校验: 未弃置且挂着视频文件."""
    if metadata.discarded_at is not None:
        raise _Refusal(DiscardSkipReason.ALREADY_DISCARDED, 409, "这部影片已是弃置状态")
    if media_count == 0:
        raise _Refusal(DiscardSkipReason.NO_MEDIA, 409, "这部影片没有挂载的视频文件, 没有可弃置的内容")


async def _require_discard_settings(repo: RepoDep, config: ConfigDep) -> list[str]:
    """校验弃置设置 (等待上传文件夹、rar), 返回现有预设原因; 不全时 409."""
    discard_config = config.hot.discard
    libraries = await repo.list_libraries()
    try:
        await asyncio.to_thread(
            check_archive_root, discard_config.archive_root, [Path(r) for lib in libraries for r in lib.roots]
        )
        await asyncio.to_thread(locate_rar, discard_config.rar_path)
    except (DiscardError, RarError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return list(discard_config.preset_reasons)


def _new_preset_reasons(presets: list[str], reasons: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(reason for reason in reasons if reason not in presets))


async def _merge_preset_reasons(config: ConfigDep, runtime: RuntimeDep, new: list[str]) -> None:
    """(fork) 把新原因并进预设. 和保存设置排同一把锁, 锁内重读, 不盖掉期间别处的改动; 只加原因不重建 worker."""
    if not new:
        return
    async with config_lock(config):
        presets = config.hot.discard.preset_reasons
        if added := _new_preset_reasons(presets, new):
            config.update({"discard": {"preset_reasons": [*presets, *added]}})
    await runtime.apply_rebuild(skip_if_unchanged=True)


async def _archive_checks(
    repo: RepoDep, record: DiscardRecord, archive_root: str, probe: RootProbe
) -> list[ArchiveCheck]:
    """逐个压缩包判断状态; ``probe`` 在一个请求内共用, 盘符 / 共享根 / 等待上传文件夹的可达性只判一次."""
    known = await repo.discard_pack_files([a.archive_path for a in record.archives])  # (fork) 换了位置的要核对大小
    return [
        await asyncio.to_thread(
            check_archive, a.archive_path, archive_root, probe, size=known.get(a.archive_path, PackFile()).size
        )
        for a in record.archives
    ]


async def _plan_restore(
    repo: RepoDep,
    metadata: Metadata,
    mode: DiscardRestoreMode,
    archive_root: str,
    probe: RootProbe,
    *,
    has_video: bool = False,
) -> bool:
    """单部与批量撤销共用的逐部判断, 返回 ``clear_only`` (真 = 只清除弃置状态, 假 = 解压放回); 不能办的抛 ``_Refusal``.

    单部端点的两种请求就是 ``RESTORE`` 与 ``CLEAR_ONLY``; ``AUTO`` 只给批量用.
    """
    if metadata.discarded_at is None:
        raise _Refusal(DiscardSkipReason.NOT_DISCARDED, 409, "这部影片不是弃置状态")
    try:
        record = DiscardRecord.model_validate(metadata.discard or {})
    except ValueError as exc:
        if mode is not DiscardRestoreMode.CLEAR_ONLY:
            # 记录坏了就不知道压缩包在哪, 不替用户决定清除; 要清除须显式只清状态 (单部请求 clear_only).
            raise _Refusal(DiscardSkipReason.RECORD_CORRUPT, 409, "弃置记录已损坏, 只能清除弃置状态") from exc
        return True
    checks = await _archive_checks(repo, record, archive_root, probe)
    # 判不了的 (盘符不在、共享断开、等待上传文件夹没了、记录在旧位置) 不能当成缺失: 缺失会引到「只清状态」,
    # 记录一丢压缩包就没人指向了.
    for archive, check in zip(record.archives, checks, strict=True):
        if check.state is ArchiveState.UNREACHABLE:
            raise _Refusal(
                DiscardSkipReason.ARCHIVE_UNREACHABLE, 409, check.describe(archive.archive_path, archive_root)
            )
        if check.state is ArchiveState.RELOCATED:
            raise _Refusal(DiscardSkipReason.ARCHIVE_RELOCATED, 409, check.describe(archive.archive_path, archive_root))
    present = [check.state is ArchiveState.PRESENT for check in checks]
    if mode is not DiscardRestoreMode.CLEAR_ONLY:  # (fork) 先于缺失判断: AUTO 会把缺失的只清状态
        await _require_none_on_cloud(
            repo, [a.archive_path for a, here in zip(record.archives, present, strict=True) if not here]
        )
    if mode is DiscardRestoreMode.RESTORE:
        for archive, found in zip(record.archives, present, strict=True):
            if not found:
                raise _Refusal(DiscardSkipReason.ARCHIVE_MISSING, 409, f"压缩包不在原位置: {archive.archive_path}")
        return False
    if mode is DiscardRestoreMode.CLEAR_ONLY:
        if any(present) and not has_video:  # (fork) 重新下载到手 (库里又有视频) 时允许只清状态, 压缩包不碰
            raise _Refusal(
                DiscardSkipReason.ARCHIVE_PRESENT,
                409,
                "压缩包还在, 只清除弃置状态会让它没有记录指向; 请直接撤销弃置放回",
            )
        return True
    if not any(present):
        return True
    if not all(present):
        raise _Refusal(
            DiscardSkipReason.ARCHIVE_PARTIAL, 409, "只有部分压缩包还在原位置, 为不丢失它们的记录已跳过, 请单部处理"
        )
    return False


async def _require_none_on_cloud(repo: RepoDep, missing: Sequence[str]) -> None:
    """(fork) 本机没有的压缩包 115 上都有: 要先取回, 不能当成丢了."""
    known = await repo.discard_pack_files(missing)
    remote = [known[path].remote_path if path in known else None for path in missing]
    if missing and all(remote):
        raise _Refusal(DiscardSkipReason.ARCHIVE_ON_CLOUD, 409, f"压缩包在 115 上, 要先取回本机: {remote[0]}")


async def _submit_group(
    repo: RepoDep, task_type: TaskType, payloads: Sequence[DiscardPayload | DiscardRestorePayload], source: str
) -> tuple[list[int], set[int], int | None]:
    """一批任务归进新建的任务组入队. 返回 (新任务 id, 复用了既有任务的影片 id, 组 id).

    排他任务 (同一部影片同时只一个) 会复用已有的, 复用的不属于本组, 不算提交. 没有新任务 / 入队失败时删掉空组.
    """
    if not payloads:
        return [], set(), None
    group = await repo.create_task_group(
        TaskGroupKind.BATCH_SUBMIT, "", {"source": source, "submissions": len(payloads)}
    )
    assert group.id is not None
    try:
        tasks = await repo.create_tasks(task_type, payloads, group_id=group.id)
    except BaseException:
        await repo.delete_task_group_if_empty(group.id)
        raise
    new_ids = [task.id for task in tasks if task.id is not None and task.group_id == group.id]
    reused = {
        mid
        for task in tasks
        if task.group_id != group.id and isinstance(mid := (task.payload or {}).get("metadata_id"), int)
    }
    if not new_ids:
        await repo.delete_task_group_if_empty(group.id)
        return [], reused, None
    return new_ids, reused, group.id


@router.post("/{metadata_id}/discard", status_code=202)
async def discard_metadata(
    metadata_id: int, req: MetadataDiscardRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> MetadataDiscardTaskResponse:
    """弃置: 视频连同外挂字幕打成 rar 放进等待上传文件夹, 校验无误后从媒体库移走; 提交 ``DISCARD`` (只经此端点入队).

    设置不全 (没设等待上传文件夹、找不到 rar) 时当场拒绝. 请求里不在预设里的原因自动加入预设.
    """
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise _NOT_FOUND.as_http()
    try:
        _require_discardable(metadata, (await repo.count_media_by_metadata_ids([metadata_id])).get(metadata_id, 0))
        presets = await _require_discard_settings(repo, config)
        _require_not_active(metadata_id, await _active_discard_ids(repo, [metadata_id]))
    except _Refusal as exc:
        raise exc.as_http() from exc
    new_reasons = _new_preset_reasons(presets, req.reasons)
    await _merge_preset_reasons(config, runtime, new_reasons)
    task = await repo.create_task(
        task_type=TaskType.DISCARD,
        payload=DiscardPayload(metadata_id=metadata_id, reasons=req.reasons, comment=req.comment),
        priority=interactive_priority(config.hot, TaskType.DISCARD),  # (fork) 交互任务提档
    )
    assert task.id is not None
    logger.info("discard submitted", task_id=task.id, metadata_id=metadata_id, new_reasons=len(new_reasons))
    return MetadataDiscardTaskResponse(task_id=task.id)


@router.post("/discard/batch", status_code=202)
async def discard_metadata_batch(
    req: MetadataDiscardBatchRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> MetadataDiscardBatchResponse:
    """批量弃置: 逐部走与单部端点相同的校验, 不满足的跳过并写明原因, 其余归入同一个任务组入队.

    设置不全时整批 409 (与单部一致). 请求里不在预设里的新原因 (只算真正入队的影片) 一次并入预设, 一批最多
    ``_DISCARD_BATCH_MAX_NEW_REASONS`` 个, 超出 422.
    """
    presets = await _require_discard_settings(repo, config)
    ids = unique_ids([item.metadata_id for item in req.items])
    active = await _active_discard_ids(repo, ids)
    metadata_by_id = {m.id: m for m in await repo.get_metadata_by_ids(ids)}
    media_counts = await repo.count_media_by_metadata_ids(ids)
    skipped: list[DiscardBatchSkipped] = []
    accepted: list[MetadataDiscardBatchItem] = []
    seen: set[int] = set()
    for item in req.items:
        mid = item.metadata_id
        if mid in seen:
            skipped.append(DiscardBatchSkipped(metadata_id=mid, reason=DiscardSkipReason.DUPLICATE, detail="重复条目"))
            continue
        seen.add(mid)
        metadata = metadata_by_id.get(mid)
        try:
            if metadata is None:
                raise _NOT_FOUND
            _require_discardable(metadata, media_counts.get(mid, 0))
            _require_not_active(mid, active)
        except _Refusal as exc:
            skipped.append(exc.as_skipped(mid))
            continue
        accepted.append(item)
    new_reasons = _new_preset_reasons(presets, [r for item in accepted for r in item.reasons])
    if len(new_reasons) > _DISCARD_BATCH_MAX_NEW_REASONS:
        raise HTTPException(status_code=422, detail=f"一批最多加入 {_DISCARD_BATCH_MAX_NEW_REASONS} 个新的预设原因")
    if accepted:
        await _merge_preset_reasons(config, runtime, new_reasons)
    task_ids, reused, group_id = await _submit_group(
        repo,
        TaskType.DISCARD,
        [DiscardPayload(metadata_id=i.metadata_id, reasons=i.reasons, comment=i.comment) for i in accepted],
        "metadata_batch_discard",
    )
    skipped.extend(
        DiscardBatchSkipped(metadata_id=mid, reason=DiscardSkipReason.TASK_ACTIVE, detail=_TASK_ACTIVE_DETAIL)
        for mid in sorted(reused)
    )
    logger.info("discard batch submitted", submitted=len(task_ids), skipped=len(skipped), group_id=group_id)
    return MetadataDiscardBatchResponse(submitted=len(task_ids), skipped=skipped, task_ids=task_ids, group_id=group_id)


@router.get("/{metadata_id}/costars")
async def list_costars(metadata_id: int, repo: RepoDep, runtime: RuntimeDep) -> MetadataCostarsResponse:
    """名单不空时漏掉的共演的处置记录: 已补入 (至少两个独立来源列了, 或用户采纳)、待审 (只有一个来源 / 身份定不下)、已撤回."""
    if await repo.get_metadata(metadata_id) is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    rows = await repo.list_costar_records(metadata_id)
    changes = (await lineage_changes(runtime.lineage_store, [metadata_id])).get(metadata_id, ())  # (fork)
    return MetadataCostarsResponse(items=[costar_item(row, changes=changes) for row in rows])


@router.post("/{metadata_id}/costars/revoke")
async def revoke_costar(
    metadata_id: int, req: MetadataCostarRevokeRequest, repo: RepoDep, runtime: RuntimeDep
) -> MetadataCostarsResponse:
    """撤回一条共演记录 (已补入或待审): 之后的重刮不再补这个人, 也不再列为待审. 已写进名单的人要重刮一次才会去掉.

    (fork) 只给程序 / 脚本用 (界面在影片页按记录撤回, 走 records 接口), 界面没有入口.
    """
    if await repo.get_metadata(metadata_id) is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    if not await repo.revoke_costar(metadata_id, req.name):
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    return await list_costars(metadata_id, repo, runtime)


async def _pack_status(
    path: str | None,
    fingerprint: str | None,
    key_id: str | None,
    archive_root: str,
    probe: RootProbe,
    known: Mapping[str, PackFile],
) -> DiscardPackStatus | None:
    if path is None:
        return None
    check = await asyncio.to_thread(check_archive, path, archive_root, probe, size=known.get(path, PackFile()).size)
    return DiscardPackStatus(
        path=path,
        state=check.state,
        found_path=check.path if check.path != path else None,
        encrypted=fingerprint is not None or key_id is not None,
        key_id=key_id,
        remote_path=known.get(path, PackFile()).remote_path,
    )


@router.post("/{metadata_id}/discard/restore-internal")
async def restore_internal_cache(
    metadata_id: int, repo: RepoDep, runtime: RuntimeDep
) -> DiscardInternalRestoreResponse:
    """(fork) 补做撤销弃置时没还原成的缓存包. 仍是弃置状态或没有待补的 409; 包不在、打不开 409 并说明."""
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    if metadata.discarded_at is not None:  # (fork)
        raise HTTPException(status_code=409, detail="这部片还是弃置状态, 请直接撤销弃置")
    try:  # 有弃置 / 撤销任务时会同时动这些缓存文件与包登记
        _require_not_active(metadata_id, await _active_discard_ids(repo, [metadata_id]))
    except _Refusal as exc:
        raise exc.as_http() from exc
    try:
        outcome = await restore_pending_internal(repo, runtime.resource_store, runtime.config.hot.discard, metadata)
    except (LookupError, RarError, OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return DiscardInternalRestoreResponse(files=outcome.files, rows=outcome.rows, conflicts=outcome.conflicts)


@router.get("/{metadata_id}/discard/archives")  # (fork)
async def get_discard_archives(metadata_id: int, repo: RepoDep, config: ConfigDep) -> MetadataDiscardArchivesResponse:
    """弃置记录里每个压缩包现在的状态: 在原位置 / 缺失 / 无法访问 (盘符或共享未连接, 判不了, 不能当成缺失)."""
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    if metadata.discarded_at is None:
        raise HTTPException(status_code=409, detail="这部影片不是弃置状态")
    try:
        record = DiscardRecord.model_validate(metadata.discard or {})  # (fork)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="弃置记录已损坏, 只能清除弃置状态") from exc
    root, probe = config.hot.discard.archive_root, RootProbe()
    checks = await _archive_checks(repo, record, root, probe)
    known = await repo.discard_pack_files(
        [path for a in record.archives for path in (a.archive_path, a.data_path, a.internal_path) if path]
    )
    return MetadataDiscardArchivesResponse(
        archives=[
            DiscardArchiveStatus(
                archive_path=a.archive_path,
                video_path=a.video.path,
                exists=check.state is ArchiveState.PRESENT,
                state=check.state,
                cause=check.cause,
                video_pack=await _pack_status(a.archive_path, a.password_id, a.key_id, root, probe, known),
                data_pack=await _pack_status(a.data_path, a.data_password_id, a.data_key_id, root, probe, known),
                internal_pack=await _pack_status(
                    a.internal_path, a.internal_password_id, a.internal_key_id, root, probe, known
                ),
            )
            for a, check in zip(record.archives, checks, strict=True)
        ]
    )


@router.post("/discard/movie-nfo/backfill", status_code=202)
async def backfill_discard_movie_nfo(repo: RepoDep, config: ConfigDep) -> MetadataDiscardTaskResponse:
    """给已弃置的影片一次性补写 ``movie.nfo``; 提交 ``DISCARD_MOVIE_NFO`` (只经此端点入队, 只能由用户触发).

    之前弃置的片没有这份副本, Emby 里只剩番号和海报. 任务对弃置记录里仍处于弃置状态的影片逐个文件夹处理: 文件夹里
    只剩这一部片才写; 已有别人写的 ``movie.nfo`` 不覆盖; 库里有整理 / 删除 / 弃置任务持锁的文件夹跳过. 不联网、
    不改数据库, 有进度、可取消; 结果 (补了几部、跳过几部及原因、Emby 自建 NFO 的提示) 留在任务记录里. 已有同类任务
    在排队或运行时 409.
    """
    if await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.TEST_MODE_UNDO,), limit=1
    ):
        raise HTTPException(status_code=409, detail="测试模式撤回在排队或运行, 请等它结束后再补写 movie.nfo")
    active = await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.DISCARD_MOVIE_NFO,), limit=1
    )
    if active:
        raise HTTPException(status_code=409, detail="已有补写 movie.nfo 的任务在排队或运行")
    task = await repo.create_task(
        task_type=TaskType.DISCARD_MOVIE_NFO,
        payload=DiscardMovieNfoPayload(),
        priority=interactive_priority(config.hot, TaskType.DISCARD_MOVIE_NFO),  # (fork) 交互任务提档
    )
    assert task.id is not None
    logger.info("discard movie nfo backfill submitted", task_id=task.id)
    return MetadataDiscardTaskResponse(task_id=task.id)


@router.post("/discard/data-pack/backfill", status_code=202)
async def backfill_discard_data_pack(repo: RepoDep, config: ConfigDep) -> MetadataDiscardTaskResponse:
    """(fork) 给存量弃置片补写 ``.data`` 包 (项目数据 zip, 放在 rar 旁); 提交 ``DISCARD_DATA_PACK`` (只经此端点入队).

    只补弃置记录里没有 ``.data`` 而压缩包还在原位置的; 已有的不动, 视频与 rar 不碰. 补写会在 115 待上传目录里新建文件,
    所以提交时该类型同时进 ``worker.held_types``: 任务排进队列后不会自己开跑, 要到任务页放行 (只能用户放行). 已有同类任务
    在排队或运行时 409.
    """
    if await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.TEST_MODE_UNDO,), limit=1
    ):
        raise HTTPException(status_code=409, detail="测试模式撤回在排队或运行, 请等它结束后再补写 .data")
    if await repo.list_tasks(
        statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.DISCARD_DATA_PACK,), limit=1
    ):
        raise HTTPException(status_code=409, detail="已有补写 .data 的任务在排队或运行")
    async with config_lock(config):
        held = list(config.hot.worker.held_types)
        if TaskType.DISCARD_DATA_PACK not in held:
            config.update({"worker": {"held_types": [str(t) for t in [*held, TaskType.DISCARD_DATA_PACK]]}})
    task = await repo.create_task(
        task_type=TaskType.DISCARD_DATA_PACK,
        payload=DiscardDataPackPayload(),
        priority=interactive_priority(config.hot, TaskType.DISCARD_DATA_PACK),
    )
    assert task.id is not None
    logger.info("discard data pack backfill submitted", task_id=task.id)
    return MetadataDiscardTaskResponse(task_id=task.id)


@router.post("/{metadata_id}/discard/restore", status_code=202)
async def restore_discard(
    metadata_id: int, req: MetadataDiscardRestoreRequest, repo: RepoDep, config: ConfigDep
) -> MetadataDiscardTaskResponse:
    """撤销弃置: 压缩包校验后解压放回原位置并重新登记; 提交 ``DISCARD_RESTORE`` (只经此端点入队).

    压缩包缺失时拒绝 (409), 须带 ``clear_only`` 才只清除状态; 压缩包仍在原位置时 ``clear_only`` 同样拒绝 (清掉后
    压缩包就没有记录指向了). 压缩包本身不删.
    """
    metadata = await repo.get_metadata(metadata_id)
    if metadata is None:
        raise _NOT_FOUND.as_http()
    try:
        info = (await repo.download_library_info([metadata.number])).get(number_key(metadata.number))
        await _plan_restore(
            repo,
            metadata,
            DiscardRestoreMode.CLEAR_ONLY if req.clear_only else DiscardRestoreMode.RESTORE,
            config.hot.discard.archive_root,
            RootProbe(),
            has_video=info is not None and info.has_video,
        )
        _require_not_active(metadata_id, await _active_discard_ids(repo, [metadata_id]))
    except _Refusal as exc:
        raise exc.as_http() from exc
    task = await repo.create_task(
        task_type=TaskType.DISCARD_RESTORE,
        payload=DiscardRestorePayload(metadata_id=metadata_id, clear_only=req.clear_only),
        priority=interactive_priority(config.hot, TaskType.DISCARD_RESTORE),  # (fork) 交互任务提档
    )
    assert task.id is not None
    logger.info("discard restore submitted", task_id=task.id, metadata_id=metadata_id, clear_only=req.clear_only)
    return MetadataDiscardTaskResponse(task_id=task.id)


@router.post("/discard/restore/batch", status_code=202)
async def restore_discard_batch(
    req: MetadataDiscardRestoreBatchRequest, repo: RepoDep, config: ConfigDep
) -> MetadataDiscardRestoreBatchResponse:
    """批量撤销弃置: 逐部走与单部端点相同的校验, 不满足的跳过并写明原因, 其余归入同一个任务组入队.

    ``mode`` 决定压缩包缺失时怎么办, 由后端逐部判断, 见 ``DiscardRestoreMode``; ``dry_run`` 只判断不入队.
    """
    ids = unique_ids(req.ids)
    active = await _active_discard_ids(repo, ids)
    metadata_by_id = {m.id: m for m in await repo.get_metadata_by_ids(ids)}
    skipped = [
        DiscardBatchSkipped(metadata_id=mid, reason=DiscardSkipReason.DUPLICATE, detail="重复条目")
        for mid in _repeated(req.ids)
    ]
    archive_root = config.hot.discard.archive_root
    probe = RootProbe()  # 一个请求内各根部的可达性只判一次
    expected_clear = None if req.expected_clear_only_ids is None else set(req.expected_clear_only_ids)
    plans: dict[int, bool] = {}
    for mid in ids:
        metadata = metadata_by_id.get(mid)
        try:
            if metadata is None:
                raise _NOT_FOUND
            clear_only = await _plan_restore(repo, metadata, req.mode, archive_root, probe)
            if expected_clear is not None and clear_only != (mid in expected_clear):
                raise _Refusal(
                    DiscardSkipReason.PLAN_CHANGED,
                    409,
                    "压缩包的状态和试算时不一样了, 为免误清弃置状态已跳过, 请重新试算后再提交",
                )
            _require_not_active(mid, active)
        except _Refusal as exc:
            skipped.append(exc.as_skipped(mid))
            continue
        plans[mid] = clear_only
    if req.dry_run:
        clears = sum(plans.values())
        return MetadataDiscardRestoreBatchResponse(
            submitted=0,
            skipped=skipped,
            task_ids=[],
            restore_count=len(plans) - clears,
            clear_only_count=clears,
            restore_ids=[mid for mid, clear in plans.items() if not clear],
            clear_only_ids=[mid for mid, clear in plans.items() if clear],
        )
    task_ids, reused, group_id = await _submit_group(
        repo,
        TaskType.DISCARD_RESTORE,
        [DiscardRestorePayload(metadata_id=mid, clear_only=clear) for mid, clear in plans.items()],
        "metadata_batch_discard_restore",
    )
    skipped.extend(
        DiscardBatchSkipped(metadata_id=mid, reason=DiscardSkipReason.TASK_ACTIVE, detail=_TASK_ACTIVE_DETAIL)
        for mid in sorted(reused)
    )
    submitted_plans = {mid: clear for mid, clear in plans.items() if mid not in reused} if task_ids else {}
    clears = sum(submitted_plans.values())
    logger.info("discard restore batch submitted", submitted=len(task_ids), skipped=len(skipped), group_id=group_id)
    return MetadataDiscardRestoreBatchResponse(
        submitted=len(task_ids),
        skipped=skipped,
        task_ids=task_ids,
        group_id=group_id,
        restore_count=len(submitted_plans) - clears,
        clear_only_count=clears,
        restore_ids=[mid for mid, clear in submitted_plans.items() if not clear],
        clear_only_ids=[mid for mid, clear in submitted_plans.items() if clear],
    )


def _repeated(ids: Sequence[int]) -> list[int]:
    """重复出现的条目 (第二次起的每一次); 保序."""
    seen: set[int] = set()
    out: list[int] = []
    for mid in ids:
        if mid in seen:
            out.append(mid)
        seen.add(mid)
    return out
