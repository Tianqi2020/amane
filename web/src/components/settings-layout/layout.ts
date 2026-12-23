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
  /** (fork) 不在设置侧栏与分页里显示 (字段仍登记, 由别处的面板取用, 如「下载」页的 JavLibrary 同步). */
  hidden?: boolean;
}

export interface LayoutGroup {
  id: string;
  pages: readonly LayoutPage[];
}

export const SETTINGS_LAYOUT = [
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
              "rescue_resolve_filled",
              "avwiki_alt_slug",
              "rescue_fault_threshold",
              "rescue_retry_max",
              "rescue_retry_batch",
              "field_priority",
              "field_blacklist",
              "field_language",
              "title_noise_patterns",
            ],
            advanced: ["field_language", "title_noise_patterns"],
          },
          {
            section: "rating",
            advanced: ["prior_mean", "min_votes", "assumed_votes", "max_votes_per_site"],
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
            ],
            advanced: [
              "minnano_film_page_reuse_days",
              "budget_retry_max_attempts",
              "anon_wall_threshold",
              "anon_wall_cooldown_minutes",
            ], // (fork) minnano 已抓过的演员页不再重抓; 预算 / 过盾补抓的次数上限
          },
          {
            section: "network",
            title: "hostRateLimits",
            fields: ["rate_limits", "default_rate_limit"],
            advanced: ["rate_limits", "default_rate_limit"],
          },

          // (fork) 原「网络与浏览器」页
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
          { section: "network", title: "proxyExits", fields: ["proxy_exits", "default_exits"] }, // (fork) 代理池
          { section: "network", title: "surfshark", fields: ["surfshark"] }, // (fork) Surfshark 密钥与节点

          // (fork) 原「r18.dev 数据库」页
          {
            section: "r18",
            fields: [
              "dsn",
              "db_name",
              "read_user",
              "read_password",
              "read_timeout",
              "download_url",
            ],
            advanced: ["db_name", "read_user", "read_password", "read_timeout"],
          },
        ],
      },
      {
        id: "images",
        blocks: [
          {
            section: "scraping",
            title: "images",
            fields: [
              "download_resources",
              "crop_poster",
              "poster_min_height", // (fork) 第六批: 海报挑选
              "poster_prefer_hires",
              "placeholder_auto",
              "verify_cover",
              "trailer_keep_days",
              "poster_ratio",
              "cover_ratio_tolerance",
              "poster_ratio_tolerance",
              "poster_crop_skip_ratio",
              "placeholder_min_bytes",
              "placeholder_min_ratio",
              "extrafanart_archive_fallback",
              "resource_recheck_hours",
              "trailer_offload_video_threshold",
            ],
            advanced: [
              "poster_ratio",
              "cover_ratio_tolerance",
              "poster_ratio_tolerance",
              "poster_crop_skip_ratio",
              "placeholder_min_bytes",
              "placeholder_min_ratio",
              "extrafanart_archive_fallback",
              "resource_recheck_hours",
              "trailer_offload_video_threshold",
            ],
          },
          // (fork) 原在「整理前检查」页: 同属图片怎么处理
          { section: "scraping", title: "existingImages", fields: ["keep_existing_images"] },
          { section: "series_catalog" }, // (fork) 系列补全刷新时下作品图片的节奏

          // (fork) 原「水印与超分」页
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
        blocks: [
          { section: "actor_scraping", advanced: ["gfriends_repo"] },
          // (fork) 原「变性/伪娘类演员标记」页
          { section: "performer_flag" },
          // (fork) FC2 社区记载的界面选项
          { section: "community_cast" },
        ],
      },
      {
        id: "names",
        blocks: [
          { section: "unmask", advanced: ["tag_exclude_sources"] },
          // (fork) 原「片商 / 厂牌名」页
          { section: "facet_names", advanced: ["studio_order", "publisher_order", "exclude"] },
          // (fork) 原「重名查重」页
          { section: "facet_dedup", advanced: ["min_confidence"] },
          // (fork) 名称中文版: 生成规则在这里, NFO 写法与界面显示各在「NFO」「片库显示」页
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
        ],
      },
    ],
  },
  {
    id: "organize",
    pages: [
      {
        id: "nfo",
        blocks: [
          {
            section: "nfo",
            fields: ["tags", "write_set", "male_actors", "lockdata", "mpaa", "backup_existing"],
          },
          // (fork) 原「整理前检查」页的第一块: 同属 nfo section
          {
            section: "nfo",
            title: "organizeChecks",
            fields: ["duplicate_check", "series_folder_check", "gate_disabled_kinds"],
          },

          // (fork) 名称中文版: NFO 各字段写原名还是中文版
          {
            section: "name_zh",
            title: "nameZhNfo",
            fields: ["nfo_title", "nfo_actors", "nfo_series", "nfo_studio", "nfo_publisher"],
          },
          // (fork) 原「媒体库默认模板」页
          { section: "library_defaults" },
        ],
      },
      { id: "media_server", blocks: [{ section: "media_server" }] },
      {
        id: "cleanup",
        blocks: [
          {
            section: "discard",
            fields: [
              "archive_root",
              "password",
              "video_password",
              "data_password",
              "internal_password",
              "recovery_percent",
              "preset_reasons",
            ],
            advanced: ["recovery_percent"],
          },
          // (fork) 清除旧文件 / 回收站
          { section: "legacy_cleanup" },
          { section: "trash" },
        ],
      },
    ],
  },
  {
    id: "library",
    pages: [
      {
        id: "library_view",
        blocks: [
          { section: "completeness" },
          { section: "feature_tags" },
          { section: "release_versions" }, // (fork) 影片版本登记表
          {
            section: "name_zh",
            title: "nameZhDisplay",
            fields: ["display_names", "display_title"],
          }, // (fork)
        ],
      },
      {
        id: "forum", // (fork) 论坛下载 (x1080x / x999x)
        blocks: [
          {
            section: "forum",
            advanced: [
              "base_url",
              "cron",
              "request_gap_min_s",
              "request_gap_max_s",
              "search_min_interval_s",
              "search_cooldown_default_s",
              "search_cooldown_max_s",
              "proxy",
            ],
          },
        ],
      },
      {
        id: "cloud115", // (fork) 115 网盘整理
        blocks: [
          {
            section: "cloud115",
            fields: [
              "login_username",
              "login_password",
              "login_app",
              "include_paths",
              "trusted_paths",
              "exclude_paths",
              "archive_root",
              "archive_groups",
              "unsorted_folder",
              "unverified_folder",
              "sources",
              "crack_models",
              "folder_rules",
              "junk_extensions",
              "junk_keywords",
              "junk_keyword_max_mb",
              "ops_per_run",
              "video_extensions",
              "subtitle_extensions",
              "list_api",
              "page_size",
              "request_gap_min_s",
              "request_gap_max_s",
              "proxy",
              "repack_folder",
              "repack_max_gb",
              "repack_downloads",
              "repack_uploads",
              "repack_daily_gb",
              "repack_proxy",
              "repack_download_direct",
              "repack_line_city",
              "fetch_folder",
              "cloud_folder",
              "upload_discards",
            ],
            advanced: [
              "unsorted_folder",
              "unverified_folder",
              "folder_rules",
              "video_extensions",
              "subtitle_extensions",
              "list_api",
              "page_size",
              "request_gap_min_s",
              "request_gap_max_s",
              "proxy",
            ],
          },
        ],
      },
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
              "api_key",
              "api_type",
              "base_url",
              "model",
              "english_model",
              "rate_limit",
              "max_concurrency",
              "timeout",
            ],
            advanced: [
              "system_prompt",
              "field_prompts",
              "rate_limit",
              "max_concurrency",
              "timeout",
            ],
          },

          // (fork) 原「智能体与语义检索」页
          { section: "agent", advanced: ["max_tokens", "retry_initial_s", "retry_max_s"] },
          { section: "semantic" }, // (fork) 原在「片库显示与检索」页: 语义检索是助理的检索工具
        ],
      },
      {
        id: "ruling",
        blocks: [
          // (fork) 原「旧 NFO 导入」页 (刮削组) 的三项: 开关在这里, 紧挨着裁决用的大模型设置
          {
            section: "nfo_import",
            title: "nfoImport",
            fields: ["auto_on_scrape", "llm_enabled"],
          },
          {
            section: "nfo_import",
            title: "ruling",
            fields: [
              "provider",
              "api_key",
              "api_type",
              "base_url",
              "model",
              "min_confidence",
              "rate_limit",
            ],
            advanced: ["rate_limit"],
          },

          // (fork) 原「审核重审」页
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
          { section: "ui" },
          // (fork) 允许访问的网段 (局域网访问)
          { section: "access" },
          // (fork) 片库「系列」页签的左右翻
          { section: "series_shelf" },
          // (fork) 原「测试模式」页
          { section: "test_mode" },
        ],
      },
      {
        id: "tasks",
        blocks: [
          {
            section: "worker",
            advanced: ["start_interval_exempt_types", "type_concurrency", "max_parked"],
          },
          { section: "watcher", advanced: ["debounce_seconds", "poll_interval_seconds"] },
          // (fork) 原在「整理前检查」页: 都是文件探测 / 扫描的调度细节
          { section: "video_info", advanced: ["probe_concurrency"] },
          { section: "file_marks", advanced: ["settle_seconds"] },
        ],
      },
      {
        id: "dependencies", // (fork) 外部程序: 状态、设置、日志三个页签, 这里登记的是「设置」页签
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
          {
            section: "logging",
            advanced: ["debug_modules", "debug_capture_images", "debug_capture_videos"],
          },
        ],
      },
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
