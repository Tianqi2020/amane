/**
 * 与后端 MetadataListParams 对齐 (snake_case).
 * 仅 UI 导航态保留 q / view / page / saved_query_id.
 *
 * 与 `lib/actors/browse.ts` 同形: schema 放在 lib 而不是路由里, 侧栏默认参数的白名单
 * (见 `lib/nav-defaults.ts`) 才能引用它 —— 从侧栏组件静态导入路由模块会把该路由的 chunk
 * 并入入口 chunk.
 */

import type { ParseKeys } from "i18next";
import { z } from "zod";
import type { FacetKind, MetadataMatchGroup, MetadataSortField } from "@/client/types.gen";
import {
  COMPLETENESS_ITEMS,
  CONTENT_TYPES,
  EMBEDDING_KINDS,
  FILE_DEFINITIONS,
  LEGACY_FILE_DEFINITIONS,
  METADATA_MATCH_KINDS,
  METADATA_SORT_FIELDS,
  MOSAICS,
  COMPILATION_FILTER_KINDS,
  LINK_LEVELS,
  SOURCE_PRESENCES,
  COMPILATION_OVERLAP_FILTERS,
  FILM_FORMS,
  PERFORMER_CATEGORIES,
  PERFORMER_FLAG_LEVELS,
  PLOT_TRANSLATION_STATES,
  SERIES_SHELF_SORTS,
  SORT_ORDERS,
} from "@/lib/exhaustive-maps";
import { favoriteFlagSchema } from "@/lib/favorite-flag"; // (fork)
import { facetIdListSchema, facetIdsOf, type FacetFilters } from "@/lib/facets";

export function isMetadataMatchKind(kind: FacetKind): kind is MetadataMatchGroup {
  return METADATA_MATCH_KINDS.some((item) => item === kind);
}

const matchAnySchema = z.preprocess(
  (value) => {
    const raw = Array.isArray(value) ? value : [value];
    return METADATA_MATCH_KINDS.filter((kind) => raw.includes(kind));
  },
  z.array(z.enum(METADATA_MATCH_KINDS)),
);

const missingItemsSchema = z
  .preprocess(
    (value) => {
      const raw = Array.isArray(value) ? value : [value];
      return COMPLETENESS_ITEMS.filter((item) => raw.includes(item));
    },
    z.array(z.enum(COMPLETENESS_ITEMS)),
  )
  .transform((items) => (items.length > 0 ? items : undefined));

export function normalizeMetadataMatchAny<
  T extends FacetFilters & { match_any?: MetadataMatchGroup[] },
>(search: T): T {
  const matchAny = METADATA_MATCH_KINDS.filter(
    (kind) => search.match_any?.includes(kind) && facetIdsOf(search, kind).length > 1,
  );
  return { ...search, match_any: matchAny.length > 0 ? matchAny : undefined };
}

/** 片库与演员详情出演作品共用的排序项; 数组顺序即菜单显示顺序. */
export const METADATA_SORT_OPTIONS = [
  { value: "updated_at", labelKey: "columns.updated" },
  { value: "created_at", labelKey: "columns.created" },
  { value: "number", labelKey: "columns.number" },
  { value: "title", labelKey: "columns.title" },
  { value: "studio", labelKey: "columns.studio" },
  { value: "release", labelKey: "columns.release" },
  { value: "score", labelKey: "columns.score" },
  { value: "file_count", labelKey: "columns.fileCount" },
  { value: "random", labelKey: "columns.random" },
] as const satisfies readonly {
  value: MetadataSortField;
  labelKey: ParseKeys<"metadata">;
}[];

/**
 * 与升降序无关的排序项: 选中后界面不显示也不翻转方向.
 *
 * 当前取值与下面的 `SEEDED_SORT_FIELDS` 重合, 但语义不同: 这里说的是方向无意义,
 * 那里说的是需要调用方额外提供参数. 任一方增项时只改对应的那一处.
 */
export const UNORDERED_SORT_FIELDS: readonly MetadataSortField[] = ["random"];

/**
 * 需要种子的排序项. 只有片库会生成并携带种子, 其它复用同一份排序菜单的页面必须过滤掉,
 * 否则选中后请求缺参数、服务端返回 422, 页面表现为空列表.
 */
export const SEEDED_SORT_FIELDS: readonly MetadataSortField[] = ["random"];

/** 去掉需要种子的排序项; 供不支持随机排序的页面构造自己的菜单. */
export function sortOptionsWithoutSeeded(): (typeof METADATA_SORT_OPTIONS)[number][] {
  return METADATA_SORT_OPTIONS.filter((option) => !SEEDED_SORT_FIELDS.includes(option.value));
}

/** 排序记忆值: 演员详情页的作品排序存于 ui store, 读取时经此校验, 非法整值丢弃. */
export const metadataSortPreferenceSchema = z.object({
  sort_by: z.enum(METADATA_SORT_FIELDS),
  order: z.enum(SORT_ORDERS),
});

export type MetadataSortPreference = z.infer<typeof metadataSortPreferenceSchema>;

/** 与后端列表默认一致: 无记忆时出演作品的顺序不变. */
export const DEFAULT_METADATA_SORT_PREFERENCE: MetadataSortPreference = {
  sort_by: "updated_at",
  order: "desc",
};

/**
 * 新的随机种子.
 *
 * 只用于「换一批」与首次进入随机排序; 种子写进地址而不是留在组件内, 保证翻页与刷新拿到同一批顺序.
 */
export function newRandomSeed(): number {
  return Math.floor(Math.random() * 0x7fffffff);
}

/** 深链或侧栏默认里可能还留着旧档位名; 未知值交给枚举校验, 再由 catch 降级. */
function normalizeDefinition(value: unknown): unknown {
  if (typeof value !== "string") return value;
  return LEGACY_FILE_DEFINITIONS[value.toLowerCase()] ?? value;
}

export const metaSearchSchema = z.object({
  q: z.string().optional(),
  semantic: z.literal(1).optional(),
  /** 语义检索的图片来源; 缺省时封面与剧照均参与. */
  kind: z.enum(EMBEDDING_KINDS).optional().catch(undefined),
  view: z.enum(["grid", "list"]).catch("grid").default("grid"),
  sort_by: z.enum(METADATA_SORT_FIELDS).optional(),
  order: z.enum(SORT_ORDERS).optional(),
  /** 随机排序的种子; 与 sort_by=random 一起出现, 决定这一批的顺序. */
  seed: z.coerce.number().int().min(0).max(0xffffffff).optional(),
  page: z.coerce.number().int().min(1).catch(1).default(1),
  actor_id: facetIdListSchema,
  director_id: facetIdListSchema,
  tag_id: facetIdListSchema,
  studio_id: facetIdListSchema,
  publisher_id: facetIdListSchema,
  series_id: facetIdListSchema,
  user_tag_id: facetIdListSchema,
  library_id: facetIdListSchema,
  match_any: matchAnySchema.optional(),
  has_files: z.enum(["true", "false"]).optional(),
  has_subtitle: z.enum(["true", "false"]).optional(),
  vr: z.enum(["true", "false"]).optional(),
  discarded: z.enum(["true", "false", "all"]).optional(), // (fork) all = 都显示
  uncensored: z.enum(["true", "false"]).optional(),
  mosaic: z.enum(MOSAICS).optional(),
  definition: z
    .preprocess(normalizeDefinition, z.enum(FILE_DEFINITIONS))
    .optional()
    .catch(undefined),
  content_type: z.enum(CONTENT_TYPES).optional(),
  saved_query_id: z.coerce.number().int().positive().optional(),
  /** 缺指定项 (任一缺即命中). */
  missing: missingItemsSchema.optional(),
  /** 缺任意必需项 (必需项在设置里配), 不含来源没有的. */
  missing_required: z.enum(["true"]).optional().catch(undefined),
  /** 任意必需项是来源没有的. */
  required_source_none: z.enum(["true"]).optional().catch(undefined),
  /** 缺指定项里只看没刮到的: 排除来源本来就没有的缺项. */
  missing_unscraped: z.enum(["true"]).optional().catch(undefined),
  /** 变性/伪娘类演员标记: 提示依据 (any = 确认 + 疑似). */
  performer_flag: z.enum(PERFORMER_FLAG_LEVELS).optional().catch(undefined),
  /** 变性/伪娘类演员标记: 类别. */
  performer_category: z.enum(PERFORMER_CATEGORIES).optional().catch(undefined),
  /** (fork) 合集识别: 种类 (none = 不是合集)、原片在不在库里、依据. */
  compilation_kind: z.enum(COMPILATION_FILTER_KINDS).optional().catch(undefined),
  compilation_presence: z.enum(SOURCE_PRESENCES).optional().catch(undefined),
  compilation_level: z.enum(LINK_LEVELS).optional().catch(undefined),
  /** (fork) 内容是否在库 (可弃置候选 / 可能已在库) 与影片形态 (配信短片). */
  compilation_overlap: z.enum(COMPILATION_OVERLAP_FILTERS).optional().catch(undefined),
  compilation_form: z.enum(FILM_FORMS).optional().catch(undefined),
  /** 简介翻译状态 (fork): untranslated = 简介仍含大量假名, ok = 有简介且不含大量假名, empty = 没有简介. */
  plot_translation: z.enum(PLOT_TRANSLATION_STATES).optional().catch(undefined),
  /** (fork) 收藏按钮: 只看收藏的影片 / 系列, 两个页签共用. */
  favorite: favoriteFlagSchema,
  /** (fork) 想要按钮: 只看想要的影片. */
  wanted: favoriteFlagSchema,
  /** (fork) 页签; 缺省是影片, 系列页签见 `components/library-shelf/`. */
  tab: z.enum(["series"]).optional().catch(undefined),
  /** (fork) 系列页签的排序, 与影片的 sort_by / order 分开记. */
  series_sort: z.enum(SERIES_SHELF_SORTS).optional().catch(undefined),
  series_order: z.enum(SORT_ORDERS).optional().catch(undefined),
});

export type MetaSearch = z.infer<typeof metaSearchSchema>;

export function clearMetadataBrowseFilters({
  view,
  sort_by,
  order,
  seed,
  semantic,
  favorite,
  wanted,
  tab,
  series_sort,
  series_order,
}: MetaSearch): MetaSearch {
  // (fork) 收藏按钮、页签与系列排序不是筛选条件, 清除筛选时保留.
  return {
    view,
    sort_by,
    order,
    seed,
    semantic,
    favorite,
    wanted,
    tab,
    series_sort,
    series_order,
    page: 1,
  };
}
