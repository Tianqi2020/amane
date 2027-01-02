/**
 * 集中定义所有 `exhaustiveTuple` 映射 - - 将 OpenAPI 联合类型转换为可在运行时
 * 迭代的只读元组. 当后端新增枚举成员时, 此处编译报错, 迫使前端同步.
 *
 * 此文件仅依赖 `@/client/types.gen` (生成的) 与 `./exhaustive` (工具函数),
 * 不依赖任何组件或路由模块, 保持 `lib/` 层的无环依赖.
 */

import type {
  ActorOverviewFilter,
  ActorSortField,
  CacheKind,
  Cloud115Category,
  Cloud115JobStatus,
  Cloud115OpReason,
  Cloud115OriginalProblem,
  Cloud115OriginalStatus,
  Cloud115PlanKind,
  Cloud115PlanView,
  CompilationFilterKind,
  CompilationKind,
  CompilationOverlapFilter,
  CompletenessItem,
  ContentType,
  DownloadableResource,
  EmbeddingKind,
  FacetDedupKind,
  FacetKind,
  FacetSortField,
  FeedItemReadState,
  FeedItemState,
  FilmForm,
  ForumSource,
  LibraryAutomation,
  LibraryIngest,
  LibrarySeriesKind,
  LinkBasis,
  LinkLevel,
  LinkMode,
  LoggingConfig,
  MediaFileStatus,
  MediaSortField,
  MetadataField,
  MetadataMatchGroup,
  PerformerCategory,
  FlagFilterLevel,
  PlotTranslationFilter,
  SeriesShelfSort,
  MetadataSortField,
  Mosaic,
  RescrapeTarget,
  RoutineType,
  SavedQueryEntity,
  ScanMode,
  SiteOutcomeKind,
  SortOrder,
  SourcePresence,
  StereoFormat,
  SubmitTaskData,
  TaskStatus,
  TaskType,
  TranscodeStatus,
  TranslationFailureKind,
} from "@/client/types.gen";
import { exhaustiveTuple } from "./exhaustive";

export type TaskPayload = SubmitTaskData["body"];

export type SubmittableTaskType = TaskPayload["type"];

/** 面板专用类型: 由页内面板发起, 不出现在手动提交入口. */
export type PanelOnlyTaskType =
  | "delete"
  | "legacy_cleanup"
  | "discard_movie_nfo"
  | "discard_data_pack"
  | "semantic_benchmark"
  | "facet_dedup"
  | "facet_names_sync"
  | "actor_dup_merge"
  | "performer_flag_sync"
  | "performer_flag_recompute"
  | "compilation_sync"
  | "javlibrary_sync"
  | "javlibrary_want"
  | "file_marks"
  | "nfo_tag_repair"
  | "genre_canonicalize"
  | "video_info_backfill"
  | "tag_translation_repair"
  | "tag_translate_leftover"
  | "actor_overview_translate";

export type ManualTaskType = Exclude<SubmittableTaskType, PanelOnlyTaskType>;

export type PayloadFor<K extends SubmittableTaskType> = Extract<TaskPayload, { type: K }>;

/** 与 `LoggingConfig.level` / WS 日志事件同源. */
export type LogLevel = NonNullable<LoggingConfig["level"]>;

export const SCAN_MODES = exhaustiveTuple<ScanMode>()("add", "remove");

export const CACHE_KINDS = exhaustiveTuple<CacheKind>()("metadata", "trans");

export const RESCRAPE_TARGETS = exhaustiveTuple<RescrapeTarget>()("metadata", "actor");

/** 查询预设的交付类型; 顺序即创建表单与筛选的选项顺序. */
export const SAVED_QUERY_ENTITIES = exhaustiveTuple<SavedQueryEntity>()(
  "metadata",
  "actor",
  "data",
);

export const CONTENT_TYPES = exhaustiveTuple<ContentType>()(
  "censored",
  "uncensored",
  "chinese",
  "western",
  "fc2",
  "amateur",
  "hentai",
);

export const MOSAICS = exhaustiveTuple<Mosaic>()("uncensored", "cracked", "leaked");

/** 顺序即优先级 (高→低). 与后端 DEFINITION_VALUES 对齐. */
export const FILE_DEFINITIONS = exhaustiveTuple<
  "8K" | "6K" | "5K" | "4K" | "1440p" | "1080p" | "720p" | "480p"
>()("8K", "6K", "5K", "4K", "1440p", "1080p", "720p", "480p");

/** 合并前的档位名 → 现档位; 与后端筛选别名一致, 大小写不敏感. */
export const LEGACY_FILE_DEFINITIONS: Record<string, (typeof FILE_DEFINITIONS)[number]> = {
  sd: "480p",
  hd: "720p",
};

/** 3D 格式 (立体排布); 顺序即菜单选项顺序. */
export const STEREO_FORMATS = exhaustiveTuple<StereoFormat>()(
  "NONE",
  "FSBS",
  "HSBS",
  "FTAB",
  "HTAB",
  "MVC",
);

export const TASK_STATUSES = exhaustiveTuple<TaskStatus>()("queued", "running", "done", "failed");

export const TASK_TYPES = exhaustiveTuple<TaskType>()(
  "refresh",
  "organize",
  "cleanup",
  "scrape",
  "upscale",
  "r18_import",
  "r18_rollback",
  "actor_scrape",
  "rescrape",
  "scan_invalid",
  "delete",
  "legacy_cleanup",
  "discard",
  "discard_restore",
  "discard_movie_nfo",
  "discard_data_pack",
  "sources_backfill",
  "sources_pages_check",
  "lineage_backfill",
  "source_gap_scan",
  "outputs_check",
  "outputs_stale_check",
  "recompute",
  "semantic_index",
  "semantic_benchmark",
  "actor_push",
  "test_mode_undo",
  "series_refresh",
  "facet_dedup",
  "facet_names_sync",
  "actor_dup_merge",
  "performer_flag_sync",
  "performer_flag_recompute",
  "compilation_sync",
  "javlibrary_sync",
  "javlibrary_want",
  "forum_search",
  "nfo_field_sync",
  "file_marks",
  "nfo_tag_repair",
  "genre_canonicalize",
  "video_info_backfill",
  "poster_upscale",
  "tag_translation_repair",
  "tag_translate_leftover",
  "actor_overview_translate",
  "review_rejudge",
  "name_localize", // (fork)
  "cloud115_scan", // (fork)
  "cloud115_apply", // (fork)
  "transcode_replace", // (fork)
);

/** (fork) 115 文件的分类; 顺序即盘点报告的行序. */
export const CLOUD115_CATEGORIES = exhaustiveTuple<Cloud115Category>()(
  "video",
  "subtitle",
  "archive",
  "image",
  "attachment",
  "junk",
  "other",
  "dir",
);

/** (fork) 115 整理的几种; 顺序即执行顺序. */
export const CLOUD115_PLAN_KINDS = exhaustiveTuple<Cloud115PlanKind>()(
  "junk",
  "identical",
  "organize_library",
  "organize_other",
  "organize_unverified",
  "review",
  "approved",
  "number_packs",
  "restore_originals",
);

/** (fork) 整理清单的几类视图. */
export const CLOUD115_PLAN_VIEWS = exhaustiveTuple<Cloud115PlanView>()(
  "junk",
  "identical",
  "organize_library",
  "organize_other",
  "organize_unverified",
  "review",
  "approved",
  "number_packs",
  "restore_originals",
  "blocked",
);

/** (fork) 原档核实的几种状态. */
export const CLOUD115_ORIGINAL_STATUSES = exhaustiveTuple<Cloud115OriginalStatus>()(
  "pending",
  "working",
  "verified",
  "packed",
  "problem",
  "ignored",
);

/** (fork) 传输的几种状态. */
export const CLOUD115_JOB_STATUSES = exhaustiveTuple<Cloud115JobStatus>()(
  "pending",
  "working",
  "waiting",
  "problem",
  "done",
  "canceled",
);

/** (fork) 转码的几种状态; 顺序即队列页的筛选顺序. */
export const TRANSCODE_STATUSES = exhaustiveTuple<TranscodeStatus>()(
  "working",
  "pending",
  "waiting",
  "problem",
  "done",
  "canceled",
);

/** (fork) 原档停下来等用户处理的原因. */
export const CLOUD115_ORIGINAL_PROBLEMS = exhaustiveTuple<Cloud115OriginalProblem>()(
  "no_number",
  "number_mismatch",
  "missing_volume",
  "unsupported",
  "wrong_password",
  "bad_archive",
  "bad_download",
  "no_video",
  "duration_mismatch",
  "same_name",
  "already_packed",
  "too_big",
  "pack_failed",
  "bad_upload",
  "changed",
);

/** (fork) 操作记录里每一步出自哪类整理. */
export const CLOUD115_OP_REASONS = exhaustiveTuple<Cloud115OpReason>()(
  "junk",
  "identical",
  "organize_library",
  "organize_other",
  "organize_unverified",
  "review",
  "approved",
  "number_packs",
  "restore_originals",
  "organize",
  "empty_dir",
  "repack",
  "upload",
  "cloud_move",
  "cloud_task",
);

export const DOWNLOADABLE_RESOURCES = exhaustiveTuple<DownloadableResource>()(
  "thumb",
  "poster",
  "extrafanart",
  "trailer",
);

export const LIBRARY_AUTOMATIONS = exhaustiveTuple<LibraryAutomation>()("none", "watch", "scrape");

export const LIBRARY_INGESTS = exhaustiveTuple<LibraryIngest>()("native", "clouddrive");

export const LIBRARY_SERIES_KINDS = exhaustiveTuple<LibrarySeriesKind>()(
  "none",
  "single",
  "series",
);

export const LINK_MODES = exhaustiveTuple<LinkMode>()("strm", "symlink");

export const MEDIA_FILE_STATUSES = exhaustiveTuple<MediaFileStatus>()(
  "pending",
  "scraped",
  "failed",
  "skip",
);

export const MEDIA_SORT_FIELDS = exhaustiveTuple<MediaSortField>()(
  "number",
  "path",
  "status",
  "size",
  "created_at",
  "updated_at",
);

export const ROUTINE_TYPES = exhaustiveTuple<RoutineType>()(
  "cleanup",
  "upscale",
  "r18_import",
  "rescrape",
  "semantic_index",
  "series_refresh",
  "poster_upscale",
  "actor_refresh",
);

export const FACET_KINDS = exhaustiveTuple<FacetKind>()(
  "actor",
  "director",
  "tag",
  "studio",
  "publisher",
  "series",
  "user_tag",
);

export const METADATA_MATCH_KINDS = exhaustiveTuple<MetadataMatchGroup>()(
  "actor",
  "director",
  "tag",
  "user_tag",
);

/** 信息完整度检查项; 顺序即界面显示顺序. */
export const COMPLETENESS_ITEMS = exhaustiveTuple<CompletenessItem>()(
  "title",
  "plot",
  "release",
  "runtime",
  "studio",
  "publisher",
  "series",
  "directors",
  "actors",
  "tags",
  "rating",
  "thumb",
  "poster",
  "extrafanart",
  "trailer",
);

export const FEED_ITEM_STATES = exhaustiveTuple<FeedItemState>()("active", "ignored", "all");

export const FEED_ITEM_READ_STATES = exhaustiveTuple<FeedItemReadState>()("unread", "read", "all");

/** 分类浏览页 kind (演员已独立为 /actors). */
/** 支持「查找重复」的分类. */
export const FACET_DEDUP_KINDS = exhaustiveTuple<FacetDedupKind>()(
  "studio",
  "publisher",
  "series",
  "actor",
  "tag",
  "director",
);

export const CATALOG_FACET_KINDS = exhaustiveTuple<Exclude<FacetKind, "actor">>()(
  "director",
  "tag",
  "studio",
  "publisher",
  "series",
  "user_tag",
);

/** 支持收藏的分类; 与后端 `FAVORITE_FACET_KINDS` 对应, 缺成员在此编译失败. */
export const FAVORITE_FACET_KINDS = exhaustiveTuple<Exclude<FacetKind, "actor" | "user_tag">>()(
  "director",
  "tag",
  "studio",
  "publisher",
  "series",
);

export const ACTOR_SORT_FIELDS = exhaustiveTuple<ActorSortField>()(
  "name",
  "count",
  "updated_at",
  "has_image",
  "birthday",
  "height",
  "bust",
  "waist",
  "hip",
  "cup",
);

/** 演员列表按简介翻译状态筛选. */
export const ACTOR_OVERVIEW_FILTERS = exhaustiveTuple<ActorOverviewFilter>()(
  "failed",
  "pending",
  "ok",
  "skipped",
);

export const MANUAL_TASK_TYPES = exhaustiveTuple<ManualTaskType>()(
  "scrape",
  "refresh",
  "organize",
  "scan_invalid",
  "cleanup",
  "upscale",
  "r18_import",
  "r18_rollback",
  "actor_scrape",
  "rescrape",
  "semantic_index",
  "actor_push",
  "series_refresh",
  "poster_upscale",
);

/** 刮削站点结果分组顺序. */
export const SITE_OUTCOME_KINDS = exhaustiveTuple<SiteOutcomeKind>()("ok", "cache_hit", "failed");

/** 翻译失败原因: 任务详情里逐类给出文案. */
export const TRANSLATION_FAILURE_KINDS = exhaustiveTuple<TranslationFailureKind>()(
  "unreachable",
  "timeout",
  "http_error",
  "model_not_found",
  "invalid_output",
  "names_altered",
  "other",
);

export const SORT_ORDERS = exhaustiveTuple<SortOrder>()("asc", "desc");

/** 语义检索的图片来源筛选; 顺序即分段控件顺序. */
export const EMBEDDING_KINDS = exhaustiveTuple<EmbeddingKind>()("cover", "still");

export const METADATA_SORT_FIELDS = exhaustiveTuple<MetadataSortField>()(
  "number",
  "title",
  "studio",
  "release",
  "created_at",
  "updated_at",
  "file_count",
  "score",
  "random",
);

export const FACET_SORT_FIELDS = exhaustiveTuple<FacetSortField>()("name", "count");

export const METADATA_FIELDS = exhaustiveTuple<MetadataField>()(
  "title",
  "plot",
  "actors",
  "directors",
  "tags",
  "series",
  "release",
  "runtime",
  "publisher",
  "studio",
  "poster_urls",
  "thumb_urls",
  "trailer_urls",
  "extrafanart",
  "score",
);

export const LOG_LEVELS = exhaustiveTuple<LogLevel>()(
  "DEBUG",
  "INFO",
  "WARNING",
  "ERROR",
  "CRITICAL",
);

/** 简介翻译状态 (fork): 片库筛选, 按影片简介里的假名判断 (untranslated = 仍含大量假名). */
export const PLOT_TRANSLATION_STATES = exhaustiveTuple<PlotTranslationFilter>()(
  "untranslated",
  "ok",
  "empty",
);

/** 片库「系列」页签的排序 (fork); 数组顺序即菜单顺序. */
export const SERIES_SHELF_SORTS = exhaustiveTuple<SeriesShelfSort>()("latest", "name", "count");

/** 变性/伪娘类演员标记 (fork): 片库筛选的提示依据与类别. */
export const PERFORMER_FLAG_LEVELS = exhaustiveTuple<FlagFilterLevel>()(
  "any",
  "confirmed",
  "suspected",
  "name_only",
);
export const PERFORMER_CATEGORIES = exhaustiveTuple<PerformerCategory>()(
  "newhalf",
  "otokonoko",
  "crossdresser",
  "crossdress_any",
  "unknown",
);

/** 合集识别 (fork): 种类、片库筛选、依据 (最可靠的在前)、原片在不在库里. */
export const COMPILATION_KINDS = exhaustiveTuple<CompilationKind>()("clips", "selection", "recut");
export const COMPILATION_FILTER_KINDS = exhaustiveTuple<CompilationFilterKind>()(
  "clips",
  "selection",
  "recut",
  "none",
);
export const LINK_BASES = exhaustiveTuple<LinkBasis>()(
  "user",
  "sound",
  "avbase",
  "plot",
  "inferred",
);
export const LINK_LEVELS = exhaustiveTuple<LinkLevel>()(
  "confirmed",
  "stated",
  "inferred",
  "candidate",
);
export const SOURCE_PRESENCES = exhaustiveTuple<SourcePresence>()("all", "some", "none");
export const COMPILATION_OVERLAP_FILTERS = exhaustiveTuple<CompilationOverlapFilter>()(
  "candidate",
  "possible",
);
export const FILM_FORMS = exhaustiveTuple<FilmForm>()("digital_short");

/** 论坛链接的来源; 顺序即默认显示顺序 (与后端 ForumSource 对齐). */
export const FORUM_SOURCES = exhaustiveTuple<ForumSource>()(
  "subtitle",
  "magnet",
  "ed2k_115_video",
  "ed2k_115_archive",
  "baidu_qr",
  "baidu_link",
  "fichier",
);
