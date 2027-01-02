/**
 * 设置页的页面布局登记表 (本 fork 自加, 上游没有).
 *
 * 配置文件的结构 (HotSettings 的顶层 section) 不变, 这里只决定界面上:
 * - 左侧导航分哪几个大类 (group), 每类有哪些页 (page);
 * - 每页由哪些「块」组成: 一个块 = 某个 section 的一部分字段 (省略 fields 表示整个 section);
 * - 哪些字段放进块底部默认收起的「高级」里.
 *
 * 保存仍按 section 部分提交 (PATCH `{section: {改了的字段}}`), 键名与已保存的值不受影响.
 *
 * 上游新增 / 改名设置时:
 * - 编译期: 下面的 `coverageCheck` 检查要求 HotSettings 里每个可见字段恰好登记一次;
 *   上游加了字段而这里没登记, `pnpm check` (tsc) 会报出缺的路径.
 * - 运行期: 万一 schema 比登记表新 (插件、没重新生成客户端), 没登记的字段落到「其它」页显示, 不会看不到.
 * 处理办法见 docs/dev/fork-settings-layout.md.
 */

import type * as schemas from "@/client/schemas.gen";

type HotSettings = typeof schemas.HotSettingsSchema;
type HotProps = HotSettings["properties"];

type RefName<R> = R extends `#/components/schemas/${infer N}` ? N : never;
type SchemaOf<P> = P extends { $ref: infer R extends string }
  ? `${RefName<R>}Schema` extends keyof typeof schemas
    ? (typeof schemas)[`${RefName<R>}Schema`]
    : never
  : never;

/** 界面上可见的 section (顶层 x-hidden 的如 plugins 不算). */
export type SectionName = {
  [K in keyof HotProps & string]: HotProps[K] extends { "x-hidden": true } ? never : K;
}[keyof HotProps & string];

type SectionProps<S extends SectionName> =
  SchemaOf<HotProps[S]> extends { properties: infer P extends Record<string, unknown> } ? P : never;

/** section 下可见的顶层字段. */
export type VisibleField<S extends SectionName> = {
  [K in keyof SectionProps<S> & string]: SectionProps<S>[K] extends { "x-hidden": true }
    ? never
    : K;
}[keyof SectionProps<S> & string];

type BlockOf<S extends SectionName> = {
  section: S;
  /** 本块包含的字段, 按登记顺序显示; 省略 = 整个 section 的全部字段 (按 schema 顺序). */
  fields?: readonly VisibleField<S>[];
  /** 放进「高级」(默认收起) 的字段; 须是本块的字段. */
  advanced?: readonly VisibleField<S>[];
  /** 块标题的 i18n 键 (settings:layout.blocks.*); 省略时用 section 名 (settings:tabs.*). */
  title?: string;
};

export type LayoutBlock = { [S in SectionName]: BlockOf<S> }[SectionName];

export interface LayoutPage {
  /** 页 id, 也是网址参数 `?section=`; 与 section 同名的页, 旧链接 `?section=<section>` 直接落在这里. */
  id: string;
  blocks: readonly LayoutBlock[];
  /** (fork) 不在设置侧栏与分页里显示 (字段仍登记, 由别处的面板取用, 如「订阅源」页的 JavLibrary 同步). */
  hidden?: boolean;
  /** (fork) 这一页的块不算该 section 的首块: 旧链接 `?section=<section>`、section 卡片与说明仍归原来那页. */
  secondary?: boolean;
  /** (fork) 很长的页: 各块排成分段, 一次看一段; 没显示的段仍挂载, 没保存的内容不丢. */
  sectioned?: boolean;
  /** (fork) 没有登记字段、内容由 settings-layout-view.tsx 的 PAGE_SHELLS 给的页. */
  panel?: boolean;
}

export interface LayoutGroup {
  id: string;
  pages: readonly LayoutPage[];
}

export const SETTINGS_LAYOUT = [
  {
    id: "account",
    pages: [
      // 账号、密码与密钥都在这一页; 密钥绑定的地址与代理 (后端 x-secret-bound-to) 必须和它放在同一块, 否则改地址时会被拒. 各站自己的凭据仍是 scraping.site_config 的一部分, 这一页用 site-credentials-form.tsx 取其中几项来改.
      {
        id: "accounts",
        secondary: true,
        blocks: [
          {
            section: "forum",
            title: "forumAccount",
            fields: ["base_url", "login_username", "login_password", "proxy"],
          },
          {
            section: "cloud115",
            title: "cloud115Account",
            fields: ["login_username", "login_password", "login_app", "proxy"],
          },
          {
            section: "actor_scraping",
            title: "dmmAccount",
            fields: ["dmm_affiliate_api_id", "dmm_affiliate_id"],
          },
          {
            section: "llm",
            title: "llmAccount",
            fields: ["api_type", "base_url", "api_key", "model", "english_model", "fallback_model"],
          },
          {
            section: "agent",
            title: "agentAccount",
            fields: ["api_type", "base_url", "api_key", "model"],
          },
          {
            section: "nfo_import",
            title: "rulingAccount",
            fields: ["provider", "api_type", "base_url", "api_key", "model", "fallback_model"],
          },
          {
            section: "media_server",
            title: "mediaAccount",
            fields: ["url", "api_key", "verify_tls"],
          },
          {
            section: "r18",
            title: "r18Account",
            fields: ["dsn", "db_name", "read_user", "read_password"],
          },
          {
            section: "discard",
            title: "discardPasswords",
            fields: ["password", "video_password", "data_password", "internal_password"],
          },
        ],
      },
      {
        id: "sites",
        blocks: [
          {
            section: "scraping",
            title: "sites",
            fields: [
              "site_config",
              "minnano_film_page_reuse_days",
              "budget_retry_max_attempts",
              "anon_wall_threshold",
              "anon_wall_cooldown_minutes",
              "rescue_timeout_seconds",
              "rescue_queue_max_seconds",
            ],
            advanced: [
              "minnano_film_page_reuse_days",
              "budget_retry_max_attempts",
              "anon_wall_threshold",
              "anon_wall_cooldown_minutes",
              "rescue_timeout_seconds",
              "rescue_queue_max_seconds",
            ],
          },
          {
            section: "r18",
            fields: [
              "read_timeout",
              "download_url",
              "external_check_hours",
              "auto_import",
              "keep_previous",
              "bucket_list_url",
              "max_row_drop_pct",
              "max_lost_hits",
              "late_retry_hours",
              "late_retry_max",
              "late_after_hours",
              "stale_days",
              "other_instance_days",
              "compare_concurrency",
              "affected_keep",
              "stale_temp_hours",
              "connect_timeout",
              "swap_retries",
              "breaker_failures",
              "breaker_pause_minutes",
            ],
            advanced: [
              "read_timeout",
              "bucket_list_url",
              "max_row_drop_pct",
              "max_lost_hits",
              "late_retry_hours",
              "late_retry_max",
              "late_after_hours",
              "stale_days",
              "other_instance_days",
              "compare_concurrency",
              "affected_keep",
              "stale_temp_hours",
              "connect_timeout",
              "swap_retries",
              "breaker_failures",
              "breaker_pause_minutes",
            ],
          },
        ],
      },
      {
        id: "network",
        blocks: [
          {
            section: "network",
            fields: [
              "proxy",
              "timeout",
              "max_retries",
              "tls_insecure_hosts",
              "host_gate_actor_first",
              "challenge_rotations",
              "rate_header_adapt",
              "rate_header_slow_fraction",
              "rate_header_max_wait_seconds",
            ],
            advanced: [
              "max_retries",
              "tls_insecure_hosts",
              "host_gate_actor_first",
              "challenge_rotations",
              "rate_header_adapt",
              "rate_header_slow_fraction",
              "rate_header_max_wait_seconds",
            ],
          },
          { section: "network", title: "proxyExits", fields: ["proxy_exits", "default_exits"] },
          { section: "network", title: "surfshark", fields: ["surfshark"] },
          {
            section: "network",
            title: "hostRateLimits",
            fields: [
              "rate_limits",
              "default_rate_limit",
              "minnano_interval_seconds",
              "minnano_total_multiple",
              "seesaawiki_interval_seconds",
              "archive_min_interval_seconds",
              "archive_429_wait_seconds",
              "archive_429_wait_max_seconds",
              "archive_queue_limit_seconds",
              "archive_queue_total_seconds",
              "archive_cooldown_seconds",
              "archive_cooldown_max_seconds",
              "archive_all_cooling_wait_seconds",
              "archive_exit_cooldown_seconds",
              "archive_exit_cooldown_max_seconds",
              "archive_max_exit_tries",
            ],
            advanced: [
              "minnano_interval_seconds",
              "minnano_total_multiple",
              "seesaawiki_interval_seconds",
              "archive_min_interval_seconds",
              "archive_429_wait_seconds",
              "archive_429_wait_max_seconds",
              "archive_queue_limit_seconds",
              "archive_queue_total_seconds",
              "archive_cooldown_seconds",
              "archive_cooldown_max_seconds",
              "archive_all_cooling_wait_seconds",
              "archive_exit_cooldown_seconds",
              "archive_exit_cooldown_max_seconds",
              "archive_max_exit_tries",
            ],
          },
        ],
      },
    ],
  },
  {
    id: "scrape",
    pages: [
      {
        id: "sources",
        blocks: [
          {
            section: "scraping",
            title: "sourceOrder",
            fields: [
              "content_routes",
              "preferred_sites",
              "preferred_fields",
              "rescue_routes",
              "costar_supplement",
              "costar_gap_narrow",
              "rescue_auto_retry",
              "online_backfill",
              "rescue_resolve_filled",
              "avwiki_alt_slug",
              "rescue_fault_threshold",
              "rescue_retry_max",
              "rescue_retry_batch",
              "field_priority",
              "field_blacklist",
              "field_language",
              "title_noise_patterns",
              "series_near_min_chars",
              "series_near_share",
            ],
            advanced: [
              "field_language",
              "title_noise_patterns",
              "series_near_min_chars",
              "series_near_share",
            ],
          },
          {
            section: "rating",
            advanced: ["prior_mean", "min_votes", "assumed_votes", "max_votes_per_site"],
          },
        ],
      },
      {
        id: "images",
        sectioned: true,
        blocks: [
          {
            section: "scraping",
            title: "images",
            fields: [
              "download_resources",
              "crop_poster",
              "poster_min_height",
              "poster_prefer_hires",
              "placeholder_auto",
              "verify_cover",
              "trailer_keep_days",
              "poster_ratio",
              "cover_ratio_tolerance",
              "poster_ratio_tolerance",
              "poster_crop_skip_ratio",
              "stills_same_picture_distance",
              "stills_compare_count",
              "archive_still_max",
              "jacket_ratio_max",
              "cover_mismatch_distance",
              "placeholder_min_bytes",
              "placeholder_min_ratio",
              "extrafanart_archive_fallback",
              "resource_recheck_hours",
              "image_fallback_retry_days",
              "trailer_offload_video_threshold",
            ],
            advanced: [
              "poster_ratio",
              "cover_ratio_tolerance",
              "poster_ratio_tolerance",
              "poster_crop_skip_ratio",
              "stills_same_picture_distance",
              "stills_compare_count",
              "archive_still_max",
              "jacket_ratio_max",
              "cover_mismatch_distance",
              "placeholder_min_bytes",
              "placeholder_min_ratio",
              "extrafanart_archive_fallback",
              "resource_recheck_hours",
              "image_fallback_retry_days",
              "trailer_offload_video_threshold",
            ],
          },
          { section: "scraping", title: "existingImages", fields: ["keep_existing_images"] },
          { section: "watermark" },
          {
            section: "sr",
            advanced: [
              "max_dim_threshold",
              "max_bytes_threshold",
              "min_short_side",
              "tile",
              "jpeg_quality",
              "concurrency",
            ],
          },
        ],
      },
      {
        id: "actor_scraping",
        sectioned: true,
        blocks: [
          {
            section: "actor_scraping",
            title: "actorProfile",
            fields: [
              "profile_sites",
              "image_sites",
              "javdb_mode",
              "fill_only_mode",
              "cache_max_age_days",
              "repost_gap_days",
              "name_period_gap_days",
              "overview_min_sentences",
              "overview_paragraph_chars",
              "recut_prefix_ratio",
              "recut_prefix_min_samples",
              "reissue_prefix_ratio",
              "reissue_prefix_min_works",
              "retry_exhausted_days",
              "misfiled_merge_min_films",
              "costar_oldest_margin_days",
              "download_images",
              "auto_scrape",
              "auto_push",
              "withdraw_untrusted",
              "defer_slow_sites",
              "defer_max_wait_seconds",
              "gfriends_repo",
              "xslist_concurrent_actors",
            ],
            advanced: [
              "gfriends_repo",
              "overview_min_sentences",
              "overview_paragraph_chars",
              "recut_prefix_ratio",
              "recut_prefix_min_samples",
              "reissue_prefix_ratio",
              "reissue_prefix_min_works",
              "xslist_concurrent_actors",
            ],
          },
          {
            section: "actor_scraping",
            title: "actorBirthday",
            fields: [
              "birthday_source_tiers",
              "birthday_placeholder_cross_check",
              "birthday_placeholder_cross_min_pairs",
              "birthday_placeholder_cross_min_conflict_ratio",
              "birthday_placeholder_detect",
              "birthday_placeholder_md_factor",
              "birthday_placeholder_day_factor",
              "birthday_placeholder_min_sample",
              "birthday_placeholder_min_count",
              "birthday_placeholder_refresh_days",
              "birthday_placeholder_manual",
            ],
          },
          {
            section: "actor_scraping",
            title: "actorIdentity",
            fields: [
              "identity_foreign_conflict_ratio",
              "identity_short_name_min_films",
              "identity_birth_year_conflict",
              "identity_height_conflict_cm",
              "identity_female_only_sites",
              "identity_ts_genres",
              "identity_virtual_genres",
              "identity_virtual_makers",
              "identity_virtual_title_keywords",
              "identity_virtual_keyword_min_films",
              "identity_anonymous_patterns",
              "identity_official_extra_min_groups",
              "identity_name_link_min",
              "off_era_before_days",
              "off_era_after_days",
              "height_review_gap_cm",
            ],
          },
          { section: "performer_flag" },
          { section: "community_cast" },
        ],
      },
      {
        id: "compilation",
        blocks: [
          {
            section: "compilation",
            title: "compilationFind",
            fields: ["enabled", "lookup", "lookup_requests", "list_in_plot"],
            advanced: ["lookup_requests"],
          },
          {
            section: "compilation",
            title: "compilationFolders",
            fields: ["folder_kinds", "folder", "series_folder"],
          },
        ],
      },
      {
        id: "names",
        sectioned: true,
        blocks: [
          { section: "unmask", advanced: ["tag_exclude_sources"] },
          { section: "facet_names", advanced: ["studio_order", "publisher_order", "exclude"] },
          { section: "facet_dedup", advanced: ["min_confidence"] },
          // 名称中文版: 怎么生成、NFO 里怎么写、界面上怎么显示
          {
            section: "name_zh",
            title: "nameZh",
            fields: [
              "enabled",
              "target",
              "translate_title",
              "machine_kinds",
              "min_sources",
              "mdcx_actor_url",
              "cron",
              "machine_minutes",
            ],
            advanced: ["min_sources", "mdcx_actor_url", "cron", "machine_minutes"],
          },
          {
            section: "name_zh",
            title: "nameZhNfo",
            fields: ["nfo_title", "nfo_actors", "nfo_series", "nfo_studio", "nfo_publisher"],
          },
          {
            section: "name_zh",
            title: "nameZhDisplay",
            fields: ["display_names", "display_title"],
          },
        ],
      },
    ],
  },
  {
    id: "files",
    pages: [
      {
        id: "nfo",
        blocks: [
          {
            section: "nfo",
            fields: [
              "tags",
              "write_set",
              "male_actors",
              "lockdata",
              "mpaa",
              "backup_existing",
              "outputs_busy_timeout_seconds",
            ],
            advanced: ["outputs_busy_timeout_seconds"],
          },
          {
            section: "nfo",
            title: "organizeChecks",
            fields: [
              "duplicate_check",
              "version_folders",
              "series_folder_check",
              "gate_disabled_kinds",
            ],
          },
          { section: "library_defaults" },
        ],
      },
      {
        id: "media_server",
        blocks: [
          {
            section: "media_server",
            fields: ["carry_bif", "refresh_after_nfo", "playback_page_size"],
          },
        ],
      },
      {
        id: "cleanup",
        blocks: [
          {
            section: "discard",
            fields: ["archive_root", "recovery_percent", "preset_reasons"],
            advanced: ["recovery_percent"],
          },
          { section: "legacy_cleanup" },
          { section: "trash" },
          { section: "undo" },
        ],
      },
      {
        id: "cloud115",
        sectioned: true,
        blocks: [
          {
            section: "cloud115",
            title: "cloud115Scope",
            fields: ["include_paths", "trusted_paths", "exclude_paths"],
          },
          {
            section: "cloud115",
            title: "cloud115Archive",
            fields: [
              "archive_root",
              "archive_mode",
              "archive_groups",
              "sources",
              "crack_models",
              "unsorted_folder",
              "unverified_folder",
              "folder_rules",
            ],
            advanced: ["unsorted_folder", "unverified_folder", "folder_rules"],
          },
          {
            section: "cloud115",
            title: "cloud115Cleanup",
            fields: [
              "junk_extensions",
              "junk_keywords",
              "junk_keyword_max_mb",
              "video_extensions",
              "subtitle_extensions",
            ],
            advanced: ["video_extensions", "subtitle_extensions"],
          },
          {
            section: "cloud115",
            title: "cloud115Repack",
            fields: [
              "repack_folder",
              "repack_max_gb",
              "repack_downloads",
              "repack_uploads",
              "repack_daily_gb",
              "repack_proxy",
              "repack_download_direct",
              "repack_line_city",
              "repack_parallel",
            ],
            advanced: ["repack_parallel"],
          },
          {
            section: "cloud115",
            title: "cloud115Fetch",
            fields: ["fetch_folder", "cloud_folder", "replace_blocking_tasks", "upload_discards"],
          },
          {
            section: "cloud115",
            title: "cloud115Pace",
            fields: [
              "ops_per_run",
              "list_api",
              "page_size",
              "request_gap_min_s",
              "request_gap_max_s",
              "read_retry_waits",
            ],
            advanced: ["read_retry_waits"],
          },
        ],
      },
      {
        id: "transcode",
        blocks: [
          {
            section: "transcode",
            title: "transcodeFiles",
            fields: ["output_folder", "source_folder", "replaced_folder", "upload_replaced"],
          },
          {
            section: "transcode",
            title: "transcodeQuality",
            fields: ["profile", "profiles", "remind_size_percent"],
          },
          {
            section: "transcode",
            title: "transcodeQueue",
            fields: ["auto_fetched", "take_repacked", "take_max_gb", "hours_start", "hours_end"],
          },
          {
            section: "transcode",
            title: "transcodeLoad",
            fields: ["min_free_memory_gb", "hardware_decode", "score_threads"],
            advanced: ["hardware_decode", "score_threads"],
          },
          {
            section: "compilation",
            title: "compilationSound",
            fields: [
              "sound_take",
              "sound_find",
              "sound_fill",
              "sound_hours_start",
              "sound_hours_end",
            ],
          },
        ],
      },
    ],
  },
  {
    id: "fetch",
    pages: [
      {
        id: "forum",
        blocks: [
          {
            section: "forum",
            fields: [
              "enabled",
              "daily_limit_per_board",
              "source_priority",
              "post_order",
              "quality_priority",
              "stop_min_quality",
              "stop_require_subtitle",
              "window_mode",
              "idle_minutes",
              "cron",
              "cron_local",
              "keepalive_hours",
              "keepalive_idle_minutes",
              "keepalive_retry_minutes",
              "request_gap_min_s",
              "request_gap_max_s",
              "search_min_interval_s",
              "search_cooldown_default_s",
              "search_cooldown_max_s",
              "window_check_seconds",
            ],
            advanced: [
              "cron",
              "cron_local",
              "request_gap_min_s",
              "request_gap_max_s",
              "search_min_interval_s",
              "search_cooldown_default_s",
              "search_cooldown_max_s",
              "window_check_seconds",
            ],
          },
        ],
      },
      // 系列补全的下图节奏与片库系列行
      { id: "series", blocks: [{ section: "series_catalog" }, { section: "series_shelf" }] },
      {
        id: "javlibrary_sync",
        hidden: true,
        blocks: [
          {
            section: "javlibrary_sync",
            advanced: [
              "interval_min_s",
              "interval_max_s",
              "list_interval_min_s",
              "list_interval_max_s",
            ],
          },
        ],
      },
    ],
  },
  {
    id: "ai",
    pages: [
      {
        id: "llm",
        blocks: [
          {
            section: "llm",
            fields: [
              "enabled",
              "translate_fields",
              "system_prompt",
              "field_prompts",
              "rate_limit",
              "max_concurrency",
              "timeout",
              "refusal_english_max_chars",
              "check_min_lost_number",
              "check_min_invented_number",
              "check_min_hiragana_alias",
              "retry_hold_streak",
              "retry_hold_base_seconds",
              "retry_hold_max_seconds",
            ],
            advanced: [
              "system_prompt",
              "field_prompts",
              "rate_limit",
              "max_concurrency",
              "timeout",
              "refusal_english_max_chars",
              "check_min_lost_number",
              "check_min_invented_number",
              "check_min_hiragana_alias",
              "retry_hold_streak",
              "retry_hold_base_seconds",
              "retry_hold_max_seconds",
            ],
          },
          {
            section: "agent",
            fields: ["thinking", "max_tokens", "retry_initial_s", "retry_max_s"],
            advanced: ["max_tokens", "retry_initial_s", "retry_max_s"],
          },
          { section: "semantic" },
        ],
      },
      {
        id: "ruling",
        blocks: [
          { section: "nfo_import", title: "nfoImport", fields: ["auto_on_scrape", "llm_enabled"] },
          {
            section: "nfo_import",
            title: "ruling",
            fields: ["min_confidence", "rate_limit", "fallback_skip_minutes"],
            advanced: ["rate_limit", "fallback_skip_minutes"],
          },
          { section: "nfo_import", title: "taskModels", fields: ["task_models"] },
          { section: "reviews" },
        ],
      },
    ],
  },
  {
    id: "system",
    pages: [
      {
        id: "ui",
        blocks: [
          { section: "ui", fields: ["hidden_features"] },
          { section: "ui", title: "trailerPlayback", fields: ["trailer_muted"] },
          { section: "completeness" },
          { section: "feature_tags" },
          { section: "release_versions" },
          { section: "access" },
          { section: "test_mode" },
        ],
      },
      { id: "cover_marks", panel: true, blocks: [] },
      {
        id: "tasks",
        blocks: [
          {
            section: "worker",
            advanced: [
              "start_interval_exempt_types",
              "type_concurrency",
              "offline_scrape_concurrency",
              "max_parked",
            ],
          },
          { section: "watcher", advanced: ["debounce_seconds", "poll_interval_seconds"] },
          { section: "video_info", advanced: ["probe_concurrency"] },
          { section: "file_marks", advanced: ["settle_seconds"] },
        ],
      },
      // 外部程序: 状态、设置、日志三个页签, 这里登记的是「设置」页签
      {
        id: "dependencies",
        blocks: [
          { section: "dependencies" },
          { section: "llm", title: "localService", fields: ["local_service"] },
          { section: "discard", title: "rar", fields: ["rar_path"] },
          {
            section: "nfo_import",
            title: "claudeCli",
            fields: ["cli_path", "cli_max_concurrency", "cli_timeout", "cli_workdir"],
            advanced: ["cli_max_concurrency", "cli_timeout", "cli_workdir"],
          },
          { section: "network", title: "browserPrograms", fields: ["browser"] },
          { section: "r18", title: "psql", fields: ["psql_path"] },
        ],
      },
      {
        id: "data",
        blocks: [
          { section: "sources" },
          { section: "backup" },
          {
            section: "logging",
            advanced: [
              "debug_modules",
              "debug_capture_images",
              "debug_capture_videos",
              "capture_body_max_mb",
            ],
          },
        ],
      },
      { id: "plugins", panel: true, blocks: [] },
    ],
  },
] as const satisfies readonly LayoutGroup[];

// ==================== 编译期: 每个可见字段恰好登记一次 ====================

type AllBlocks = (typeof SETTINGS_LAYOUT)[number]["pages"][number]["blocks"][number];

type AssignedFields<S extends SectionName> =
  Extract<AllBlocks, { section: S }> extends infer B
    ? B extends { fields: readonly (infer F)[] }
      ? F
      : B extends { section: S }
        ? VisibleField<S>
        : never
    : never;

type Missing = {
  [S in SectionName]: `${S}.${Exclude<VisibleField<S>, AssignedFields<S>>}`;
}[SectionName];

/** 整块 (不写 fields) 的 section 不能再拆出别的块, 否则同一字段出现两次. */
type WholeTwice = {
  [S in SectionName]: Extract<AllBlocks, { section: S }> extends infer B
    ? [B] extends [never]
      ? never
      : Extract<B, { fields: readonly unknown[] }> extends never
        ? never
        : Exclude<B, { fields: readonly unknown[] }> extends never
          ? never
          : S
    : never;
}[SectionName];

/**
 * 报错时把鼠标放在 `coverageCheck` 上看缺的是哪些路径 (形如 `scraping.new_field`),
 * 把它们登记到上面合适的页里.
 */
const coverageCheck: [Missing] extends [never] ? true : Missing = true;
const wholeTwiceCheck: [WholeTwice] extends [never] ? true : WholeTwice = true;
void coverageCheck;
void wholeTwiceCheck;
