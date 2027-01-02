"""提交请求 → 任务 payload: 库内任务由 library_id 派生 path, REFRESH / SCAN_INVALID 另派生 recursive / patterns."""

from typing import TYPE_CHECKING, assert_never

from ...db.models import TaskType
from ...handlers import (
    ActorDupMergePayload,  # (fork)
    ActorOverviewTranslatePayload,
    ActorPushPayload,
    ActorScrapePayload,
    CleanupPayload,
    DeletePayload,
    FacetDedupPayload,  # (fork)
    FacetNamesSyncPayload,
    GenreCanonicalizePayload,
    LegacyCleanupPayload,
    NfoTagRepairPayload,
    OrganizePayload,
    PosterUpscalePayload,  # (fork)
    R18ImportPayload,
    R18RollbackPayload,  # (fork)
    RefreshPayload,
    RescrapePayload,
    ScanInvalidPayload,
    ScrapePayload,
    SemanticBenchmarkPayload,
    SemanticIndexPayload,
    SeriesRefreshPayload,  # (fork)
    TagTranslateLeftoverPayload,
    TagTranslationRepairPayload,
    UpscalePayload,
    VideoInfoBackfillPayload,  # (fork)
)
from ..models import (
    ActorDupMergeSubmission,  # (fork)
    ActorOverviewTranslateSubmission,
    ActorPushSubmission,
    ActorScrapeSubmission,
    CleanupSubmission,
    DeleteSubmission,
    FacetDedupSubmission,  # (fork)
    FacetNamesSyncSubmission,
    GenreCanonicalizeSubmission,
    LegacyCleanupSubmission,
    NfoTagRepairSubmission,
    OrganizeSubmission,
    PosterUpscaleSubmission,  # (fork)
    R18ImportSubmission,
    R18RollbackSubmission,  # (fork)
    RefreshSubmission,
    RescrapeSubmission,
    ScanInvalidSubmission,
    ScrapeSubmission,
    SemanticBenchmarkSubmission,
    SemanticIndexSubmission,
    SeriesRefreshSubmission,  # (fork)
    TagTranslateLeftoverSubmission,
    TagTranslationRepairSubmission,
    TaskSubmission,
    UpscaleSubmission,
    VideoInfoBackfillSubmission,  # (fork)
)

if TYPE_CHECKING:
    from ...db.repository import Repository

ResolvedPayload = (
    RefreshPayload
    | ScrapePayload
    | ScanInvalidPayload
    | DeletePayload
    | LegacyCleanupPayload  # (fork)
    | OrganizePayload
    | CleanupPayload
    | UpscalePayload
    | R18ImportPayload
    | R18RollbackPayload
    | ActorScrapePayload
    | ActorPushPayload
    | ActorOverviewTranslatePayload  # (fork)
    | RescrapePayload
    | SemanticIndexPayload
    | SemanticBenchmarkPayload
    | SeriesRefreshPayload  # (fork)
    | PosterUpscalePayload
    | FacetDedupPayload
    | FacetNamesSyncPayload
    | ActorDupMergePayload
    | NfoTagRepairPayload
    | GenreCanonicalizePayload
    | VideoInfoBackfillPayload
    | TagTranslationRepairPayload
    | TagTranslateLeftoverPayload
)


MANAGEMENT_TASK_TYPES = frozenset(
    {
        TaskType.ACTOR_DUP_MERGE,
        TaskType.FACET_DEDUP,
        TaskType.FACET_NAMES_SYNC,
        TaskType.GENRE_CANONICALIZE,
        TaskType.NFO_TAG_REPAIR,
        TaskType.TAG_TRANSLATION_REPAIR,
        TaskType.TAG_TRANSLATE_LEFTOVER,
        TaskType.REVIEW_REJUDGE,
    }
)
"""(fork) 用户手动发起的库内管理类 / 维护类任务 (不做联网刮削、不挪文件: 改库内记录与库内 NFO, 标签翻译类可能调 LLM; 一次一个): 入队比普通刮削高一级, 不排在几千个刮削任务后面 (Q224)."""

MANAGEMENT_TASK_PRIORITY = 1
"""普通刮削是 0; 调度按 ``priority`` 降序认领. 只有用户经提交入口 / 重审接口手动发起的才用, 刮削后继与自动排的任务不用."""


def submission_priority(task_type: TaskType) -> int:
    """用户手动提交某类任务的入队优先级: 管理类高一级, 其余 0."""
    return MANAGEMENT_TASK_PRIORITY if task_type in MANAGEMENT_TASK_TYPES else 0


async def resolve_submission(req: TaskSubmission, repo: Repository) -> tuple[TaskType, ResolvedPayload]:
    match req:
        case RefreshSubmission():
            await req.resolve(repo)
            return TaskType.REFRESH, req
        case OrganizeSubmission():
            await req.resolve(repo)
            return TaskType.ORGANIZE, req
        case DeleteSubmission():
            return TaskType.DELETE, req
        case LegacyCleanupSubmission():  # (fork)
            return TaskType.LEGACY_CLEANUP, req
        case ScanInvalidSubmission():
            await req.resolve(repo)
            return TaskType.SCAN_INVALID, req
        case ScrapeSubmission():
            return TaskType.SCRAPE, await req.resolve(repo)
        case CleanupSubmission():
            return TaskType.CLEANUP, CleanupPayload(
                remove_missing_files=req.remove_missing_files,
                remove_unreferenced_resources=req.remove_unreferenced_resources,
            )
        case UpscaleSubmission():
            return TaskType.UPSCALE, UpscalePayload(
                max_dim_threshold=req.max_dim_threshold, max_bytes_threshold=req.max_bytes_threshold, limit=req.limit
            )
        case R18ImportSubmission():
            return TaskType.R18_IMPORT, R18ImportPayload(
                force=req.force, import_now=req.import_now, allow_lost_hits=req.allow_lost_hits
            )
        case R18RollbackSubmission():  # (fork)
            return TaskType.R18_ROLLBACK, R18RollbackPayload()
        case ActorScrapeSubmission():
            return TaskType.ACTOR_SCRAPE, ActorScrapePayload(
                actor_id=req.actor_id,
                use_cache=req.use_cache,
                ask_javdb=req.ask_javdb,
                sync_nfo=True,
                recheck_misses=True,  # (fork) 用户手动提交: 不沿用「查无」记忆
            )  # (fork) javdb 按需: 只有单个演员页手动重刮才问
        case ActorPushSubmission():
            return TaskType.ACTOR_PUSH, ActorPushPayload(actor_ids=req.actor_ids, force=req.force)
        case ActorOverviewTranslateSubmission():
            return TaskType.ACTOR_OVERVIEW_TRANSLATE, ActorOverviewTranslatePayload(
                actor_ids=req.actor_ids,
                force=req.force,
                force_lang=req.force_lang,
                confirm_all=req.confirm_all,
                keep_taglines=req.keep_taglines,
                push_after=req.push_after,
            )
        case RescrapeSubmission():
            return TaskType.RESCRAPE, RescrapePayload(
                limit=req.limit, min_age_days=req.min_age_days, targets=req.targets
            )
        case SemanticIndexSubmission():
            return TaskType.SEMANTIC_INDEX, SemanticIndexPayload(limit=req.limit, force=req.force, kinds=req.kinds)
        case SemanticBenchmarkSubmission():
            return TaskType.SEMANTIC_BENCHMARK, SemanticBenchmarkPayload()
        case SeriesRefreshSubmission():  # (fork)
            return TaskType.SERIES_REFRESH, SeriesRefreshPayload(
                series_id=req.series_id,
                catalog_id=req.catalog_id,
                subscribed_only=req.subscribed_only,
                subscribe=req.subscribe,
                reclassify=req.reclassify,
                prune_links=req.prune_links,
                dry_run=req.dry_run,
            )
        case PosterUpscaleSubmission():
            return TaskType.POSTER_UPSCALE, PosterUpscalePayload.model_validate(req.model_dump(exclude={"type"}))
        case FacetDedupSubmission():
            return TaskType.FACET_DEDUP, FacetDedupPayload(kind=req.kind, sync_nfo=req.sync_nfo)
        case FacetNamesSyncSubmission():
            return TaskType.FACET_NAMES_SYNC, FacetNamesSyncPayload(
                dry_run=req.dry_run, revert_task_id=req.revert_task_id
            )
        case GenreCanonicalizeSubmission():
            return TaskType.GENRE_CANONICALIZE, GenreCanonicalizePayload(
                dry_run=req.dry_run, use_llm=req.use_llm, tags=req.tags, sync_nfo=req.sync_nfo
            )
        case ActorDupMergeSubmission():
            return TaskType.ACTOR_DUP_MERGE, ActorDupMergePayload(dry_run=req.dry_run, sync_nfo=req.sync_nfo)
        case NfoTagRepairSubmission():
            return TaskType.NFO_TAG_REPAIR, NfoTagRepairPayload()
        case VideoInfoBackfillSubmission():
            return TaskType.VIDEO_INFO_BACKFILL, VideoInfoBackfillPayload(
                library_id=req.library_id, subtitles_only=req.subtitles_only
            )
        case TagTranslationRepairSubmission():
            return TaskType.TAG_TRANSLATION_REPAIR, TagTranslationRepairPayload()
        case TagTranslateLeftoverSubmission():
            return TaskType.TAG_TRANSLATE_LEFTOVER, TagTranslateLeftoverPayload(dry_run=req.dry_run)
        case _:
            assert_never(req)
