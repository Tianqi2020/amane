/**
 * 与后端 ActorBrowseParams 对齐 (snake_case).
 * 仅 UI 导航态保留 q / view / page.
 */

import type { ParseKeys } from "i18next";
import { z } from "zod";
import type { ActorGender, ActorOverviewFilter, ListActorsData } from "@/client/types.gen";
import { ACTOR_OVERVIEW_FILTERS, ACTOR_SORT_FIELDS, SORT_ORDERS } from "@/lib/exhaustive-maps";
import { coerceIdList, facetIdListSchema } from "@/lib/facets";
import { favoriteFlagSchema } from "@/lib/favorite-flag"; // (fork)

export type ActorListQuery = NonNullable<ListActorsData["query"]>;

export const ACTOR_GENDERS = [
  "female",
  "male",
  "unknown",
  "virtual",
] as const satisfies readonly ActorGender[];

/** `/actors` 未带 gender 时的默认筛选; 从 URL 剥掉. 显式清空写入 `[]` 表示不限. */
export const DEFAULT_ACTOR_GENDER_FILTER = ["female"] as const satisfies readonly ActorGender[];

export const ACTOR_FILTER_KEYS = [
  "has_person",
  "has_image",
  "no_info", // (fork) 没有人物信息的演员: 缺省不限 / only 只显示 / hide 不显示
  "no_image", // (fork) 没有头像的演员, 同上
  "unknown_gender", // (fork) 性别未知的演员, 同上 (only 盖过性别多选)
  "filmless", // (fork) 没有作品的演员: 缺省不显示 / show 显示 / only 只显示
  "user_tag_id",
  "user_tag_match",
  "gender",
  "birthday_min",
  "birthday_max",
  "height_min",
  "height_max",
  "bust_min",
  "bust_max",
  "waist_min",
  "waist_max",
  "hip_min",
  "hip_max",
  "cup_min",
  "cup_max",
  "birthplace",
  "overview_translation",
] as const;

export type ActorFilterKey = (typeof ACTOR_FILTER_KEYS)[number];

export type ActorTriBool = "true" | "false";

/** 无信息 / 无头像 / 未知性别的三态 (缺省 = 不限). */
export const ACTOR_PRESENCE = ["only", "hide"] as const;
export type ActorPresence = (typeof ACTOR_PRESENCE)[number];

/** 没有作品的演员的三态 (缺省 = 不显示). */
export const ACTOR_FILMLESS = ["show", "only"] as const;
export type ActorFilmless = (typeof ACTOR_FILMLESS)[number];

/** 面板与已选条件共用的筛选值. 缺省性别为女, 空列表表示不限. */
export type ActorFilterValues = ActorUserTagFilter & {
  gender: ActorGender[];
  has_person?: ActorTriBool;
  has_image?: ActorTriBool;
  /** (fork) 无信息 / 无头像 / 未知性别: 缺省不限; only 只显示这些; hide 不显示这些. */
  no_info?: ActorPresence;
  no_image?: ActorPresence;
  unknown_gender?: ActorPresence;
  /** (fork) 没有作品的演员: 缺省不显示 (前端默认, 后端默认列出全部); show 一并显示; only 只显示这些. */
  filmless?: ActorFilmless;
  birthday_min?: string;
  birthday_max?: string;
  height_min?: number;
  height_max?: number;
  bust_min?: number;
  bust_max?: number;
  waist_min?: number;
  waist_max?: number;
  hip_min?: number;
  hip_max?: number;
  cup_min?: string;
  cup_max?: string;
  birthplace?: string;
  overview_translation?: ActorOverviewFilter;
};

type ActorUserTagFilter = {
  user_tag_id?: number[];
  user_tag_match?: "any";
};

export type ActorFilterPatch = Partial<ActorFilterValues>;

type MetadataKey = ParseKeys<"metadata">;

export type ActorRangeFilterKind = "date" | "int" | "cup";

export const ACTOR_RANGE_FILTERS = [
  {
    min: "birthday_min",
    max: "birthday_max",
    labelKey: "browse.person.birthday",
    kind: "date",
  },
  {
    min: "height_min",
    max: "height_max",
    labelKey: "browse.person.height",
    kind: "int",
  },
  {
    min: "cup_min",
    max: "cup_max",
    labelKey: "browse.person.cup",
    kind: "cup",
  },
  {
    min: "bust_min",
    max: "bust_max",
    labelKey: "browse.person.bust",
    kind: "int",
  },
  {
    min: "waist_min",
    max: "waist_max",
    labelKey: "browse.person.waist",
    kind: "int",
  },
  {
    min: "hip_min",
    max: "hip_max",
    labelKey: "browse.person.hip",
    kind: "int",
  },
] as const satisfies readonly {
  min: ActorFilterKey;
  max: ActorFilterKey;
  labelKey: MetadataKey;
  kind: ActorRangeFilterKind;
}[];

export type ActorRangeFilter = (typeof ACTOR_RANGE_FILTERS)[number];

function isActorGender(value: string): value is ActorGender {
  return (ACTOR_GENDERS as readonly string[]).includes(value);
}

export function coerceGenderList(value: unknown): ActorGender[] | undefined {
  if (value == null || value === "") return undefined;
  const raw = Array.isArray(value) ? value : [value];
  if (raw.length === 0) return [];
  const out: ActorGender[] = [];
  const seen = new Set<ActorGender>();
  for (const item of raw) {
    if (typeof item !== "string" || !isActorGender(item)) continue;
    if (seen.has(item)) continue;
    seen.add(item);
    out.push(item);
  }
  return out.length > 0 ? out : undefined;
}

export function coerceOptionalInt(value: unknown): number | undefined {
  if (value == null || value === "") return undefined;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isInteger(n) || n < 0) return undefined;
  return n;
}

export function coerceOptionalStr(value: unknown): string | undefined {
  if (value == null) return undefined;
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  return trimmed || undefined;
}

const genderListSchema = z.preprocess(coerceGenderList, z.array(z.enum(ACTOR_GENDERS)).optional());
const optionalIntSchema = z.preprocess(
  coerceOptionalInt,
  z.number().int().nonnegative().optional(),
);
const optionalStrSchema = z.preprocess(coerceOptionalStr, z.string().optional());

export const actorFilterSearchSchema = z.object({
  has_person: z.enum(["true", "false"]).optional(),
  has_image: z.enum(["true", "false"]).optional(),
  no_info: z.enum(ACTOR_PRESENCE).optional().catch(undefined), // (fork) 无信息的演员三态
  no_image: z.enum(ACTOR_PRESENCE).optional().catch(undefined), // (fork) 无头像的演员三态
  unknown_gender: z.enum(ACTOR_PRESENCE).optional().catch(undefined), // (fork) 未知性别的演员三态
  filmless: z.enum(ACTOR_FILMLESS).optional().catch(undefined), // (fork) 没有作品的演员三态
  include_filmless: z.boolean().optional().catch(undefined), // 旧地址 (等同 filmless=show), 读时并入 filmless
  user_tag_id: facetIdListSchema,
  user_tag_match: z.literal("any").optional().catch(undefined),
  gender: genderListSchema,
  birthday_min: optionalStrSchema,
  birthday_max: optionalStrSchema,
  height_min: optionalIntSchema,
  height_max: optionalIntSchema,
  bust_min: optionalIntSchema,
  bust_max: optionalIntSchema,
  waist_min: optionalIntSchema,
  waist_max: optionalIntSchema,
  hip_min: optionalIntSchema,
  hip_max: optionalIntSchema,
  cup_min: optionalStrSchema,
  cup_max: optionalStrSchema,
  birthplace: optionalStrSchema,
  overview_translation: z.enum(ACTOR_OVERVIEW_FILTERS).optional().catch(undefined),
});

export const actorsBrowseSearchSchema = z.object({
  q: z.string().optional(),
  view: z.enum(["grid", "list"]).catch("grid").default("grid"),
  sort_by: z.enum(ACTOR_SORT_FIELDS).catch("count").default("count"),
  order: z.enum(SORT_ORDERS).catch("desc").default("desc"),
  page: z.coerce.number().int().min(1).catch(1).default(1),
  saved_query_id: z.coerce.number().int().positive().optional(),
  /** (fork) 收藏按钮: 只看收藏的演员. */
  favorite: favoriteFlagSchema,
  ...actorFilterSearchSchema.shape,
});

export type ActorsBrowseSearch = z.infer<typeof actorsBrowseSearchSchema>;

export function normalizeActorUserTagFilter<T extends ActorUserTagFilter>(filters: T): T {
  const user_tag_id = coerceIdList(filters.user_tag_id);
  return {
    ...filters,
    user_tag_id,
    user_tag_match:
      user_tag_id && user_tag_id.length > 1 && filters.user_tag_match === "any" ? "any" : undefined,
  };
}

/** URL 未带 gender → 默认女演员; `[]` 表示不限. */
function resolvedActorGenders(search: Pick<ActorsBrowseSearch, "gender">): ActorGender[] {
  return search.gender ?? [...DEFAULT_ACTOR_GENDER_FILTER];
}

/** 三态取值: 新参数 `filmless`, 旧地址里的 `include_filmless=true` 当作 show. */
function resolvedFilmless(search: ActorsBrowseSearch): ActorFilmless | undefined {
  return search.filmless ?? (search.include_filmless === true ? "show" : undefined);
}

/**
 * 旧地址里的 `has_person` / `has_image` 并入三态: `false` (无信息 / 无头像) 当作只显示, `true` 当作不显示无信息 / 无头像的.
 * 新参数优先.
 */
function resolvedPresence(
  presence: ActorPresence | undefined,
  legacy: ActorTriBool | undefined,
): ActorPresence | undefined {
  if (presence != null) return presence;
  if (legacy === "false") return "only";
  if (legacy === "true") return "hide";
  return undefined;
}

export function actorFilterValuesFromSearch(search: ActorsBrowseSearch): ActorFilterValues {
  return {
    gender: resolvedActorGenders(search),
    no_info: resolvedPresence(search.no_info, search.has_person),
    no_image: resolvedPresence(search.no_image, search.has_image),
    unknown_gender: search.unknown_gender,
    filmless: resolvedFilmless(search), // (fork)
    user_tag_id: search.user_tag_id,
    user_tag_match: search.user_tag_match,
    birthday_min: search.birthday_min,
    birthday_max: search.birthday_max,
    height_min: search.height_min,
    height_max: search.height_max,
    bust_min: search.bust_min,
    bust_max: search.bust_max,
    waist_min: search.waist_min,
    waist_max: search.waist_max,
    hip_min: search.hip_min,
    hip_max: search.hip_max,
    cup_min: search.cup_min,
    cup_max: search.cup_max,
    birthplace: search.birthplace,
    overview_translation: search.overview_translation,
  };
}

export function actorListQueryFromSearch(search: ActorsBrowseSearch): ActorListQuery {
  const gender = resolvedActorGenders(search);
  const { user_tag_id, user_tag_match } = normalizeActorUserTagFilter(search);
  return {
    search: search.q || undefined,
    sort_by: search.sort_by,
    order: search.order,
    no_info: resolvedPresence(search.no_info, search.has_person) ?? "include",
    no_image: resolvedPresence(search.no_image, search.has_image) ?? "include",
    unknown_gender: search.unknown_gender ?? "include",
    // (fork) 隐藏零作品演员: 后端默认列出全部 (上游行为), 列表页默认传 false; 按已存查询 (saved_query_id) 浏览时不套这个过滤.
    ...(search.saved_query_id == null
      ? {
          filmless:
            resolvedFilmless(search) === "only"
              ? "only"
              : resolvedFilmless(search) === "show"
                ? "include"
                : "hide",
        }
      : {}),
    // 只看未知性别时不再带性别多选 (含列表页默认的女演员): 两个条件叠在一起永远是空列表
    gender: search.unknown_gender === "only" || gender.length === 0 ? undefined : gender,
    user_tag_ids: user_tag_id,
    user_tag_match,
    birthday_min: search.birthday_min,
    birthday_max: search.birthday_max,
    height_min: search.height_min,
    height_max: search.height_max,
    bust_min: search.bust_min,
    bust_max: search.bust_max,
    waist_min: search.waist_min,
    waist_max: search.waist_max,
    hip_min: search.hip_min,
    hip_max: search.hip_max,
    cup_min: search.cup_min,
    cup_max: search.cup_max,
    birthplace: search.birthplace,
    overview_translation: search.overview_translation,
    ...(search.saved_query_id != null ? { saved_query_id: search.saved_query_id } : {}),
    ...(search.favorite ? { favorite: true } : {}), // (fork)
  };
}

export function mergeActorFilterPatch(
  prev: ActorsBrowseSearch,
  patch: ActorFilterPatch,
): ActorsBrowseSearch {
  const next: ActorsBrowseSearch = { ...prev, page: 1 };
  if ("gender" in patch) {
    next.gender = patch.gender ?? [];
  }
  if ("no_info" in patch) {
    next.no_info = patch.no_info;
    next.has_person = undefined; // 旧参数让位给三态
  }
  if ("no_image" in patch) {
    next.no_image = patch.no_image;
    next.has_image = undefined;
  }
  if ("unknown_gender" in patch) next.unknown_gender = patch.unknown_gender;
  if ("filmless" in patch) {
    next.filmless = patch.filmless;
    next.include_filmless = undefined; // 旧参数让位给三态
  }
  if ("user_tag_id" in patch) next.user_tag_id = patch.user_tag_id;
  if ("user_tag_match" in patch) next.user_tag_match = patch.user_tag_match;
  if ("birthday_min" in patch) next.birthday_min = patch.birthday_min;
  if ("birthday_max" in patch) next.birthday_max = patch.birthday_max;
  if ("height_min" in patch) next.height_min = patch.height_min;
  if ("height_max" in patch) next.height_max = patch.height_max;
  if ("bust_min" in patch) next.bust_min = patch.bust_min;
  if ("bust_max" in patch) next.bust_max = patch.bust_max;
  if ("waist_min" in patch) next.waist_min = patch.waist_min;
  if ("waist_max" in patch) next.waist_max = patch.waist_max;
  if ("hip_min" in patch) next.hip_min = patch.hip_min;
  if ("hip_max" in patch) next.hip_max = patch.hip_max;
  if ("cup_min" in patch) next.cup_min = patch.cup_min;
  if ("cup_max" in patch) next.cup_max = patch.cup_max;
  if ("birthplace" in patch) next.birthplace = patch.birthplace;
  if ("overview_translation" in patch) next.overview_translation = patch.overview_translation;
  return normalizeActorUserTagFilter(next);
}

export function clearActorBrowseFilters({
  view,
  sort_by,
  order,
  favorite,
}: ActorsBrowseSearch): ActorsBrowseSearch {
  // (fork) 收藏按钮不是筛选条件, 清除筛选时保留.
  return { view, sort_by, order, favorite, page: 1, gender: [] };
}

const calendarDateSchema = z.iso.date();

type ActorRangeInputKind = ActorRangeFilterKind | "age";

export function parseActorRangeInput(
  kind: ActorRangeInputKind,
  lower: string,
  upper: string,
  asOf: Date = new Date(),
): { min: string | undefined; max: string | undefined } | { error: "date" | "int" | "order" } {
  const values = [lower.trim(), upper.trim()];
  if (
    kind === "date" &&
    values.some(
      (value) =>
        value && (value.startsWith("0000") || !calendarDateSchema.safeParse(value).success),
    )
  ) {
    return { error: "date" };
  }
  const numeric = kind === "int" || kind === "age";
  if (
    numeric &&
    values.some(
      (value) =>
        value &&
        (!/^\d+$/.test(value) ||
          !Number.isSafeInteger(Number(value)) ||
          (kind === "age" && Number(value) >= asOf.getFullYear())),
    )
  ) {
    return { error: "int" };
  }
  const [min, max] = values.map((value) =>
    value ? (numeric ? String(Number(value)) : value.toUpperCase()) : undefined,
  );
  if (min != null && max != null && (numeric ? Number(min) > Number(max) : min > max)) {
    return { error: "order" };
  }
  return { min, max };
}

function calendarDateYearsAgo(years: number, asOf: Date): string {
  const date = new Date(asOf);
  date.setFullYear(date.getFullYear() - years);
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part, index) => String(part).padStart(index === 0 ? 4 : 2, "0"))
    .join("-");
}

/** 年龄与生日复用同一对 URL 参数. */
export function birthdayBoundsFromAge(
  min: string | undefined,
  max: string | undefined,
  asOf: Date = new Date(),
): Pick<ActorFilterValues, "birthday_min" | "birthday_max"> {
  return {
    birthday_max: min != null ? calendarDateYearsAgo(Number(min), asOf) : undefined,
    birthday_min: max != null ? calendarDateYearsAgo(Number(max), asOf) : undefined,
  };
}

export function clearActorFilterKeys(
  prev: ActorsBrowseSearch,
  keys: readonly ActorFilterKey[],
): ActorsBrowseSearch {
  const next: ActorsBrowseSearch = { ...prev, page: 1 };
  for (const key of keys) {
    if (key === "gender") {
      next.gender = [];
    } else {
      next[key] = undefined;
    }
  }
  return normalizeActorUserTagFilter(next);
}

function actorGenderFilterIsDefault(gender: readonly ActorGender[]): boolean {
  return (
    gender.length === DEFAULT_ACTOR_GENDER_FILTER.length &&
    gender.every((g, i) => g === DEFAULT_ACTOR_GENDER_FILTER[i])
  );
}

function hasNonGenderActorFilters(filters: ActorFilterValues): boolean {
  if (filters.no_info != null || filters.no_image != null || filters.unknown_gender != null)
    return true;
  if (filters.filmless != null) return true; // (fork) 没有作品的演员
  if (filters.user_tag_id?.length) return true;
  if (filters.birthplace != null || filters.overview_translation != null) return true;
  for (const range of ACTOR_RANGE_FILTERS) {
    if (filters[range.min] != null || filters[range.max] != null) return true;
  }
  return false;
}

export function hasActiveActorFilters(filters: ActorFilterValues): boolean {
  if (filters.gender.length > 0) return true;
  return hasNonGenderActorFilters(filters);
}

/** 相对页面默认 (仅女演员) 是否另有筛选 — 用于图标高亮 / 展开面板, 不含默认 gender. */
export function hasNonDefaultActorFilters(filters: ActorFilterValues): boolean {
  if (!actorGenderFilterIsDefault(filters.gender)) return true;
  return hasNonGenderActorFilters(filters);
}

export function formatActorRangeChip(
  label: string,
  min: string | number | undefined,
  max: string | number | undefined,
): string {
  if (min != null && max != null) return `${label} ${min}–${max}`;
  if (min != null) return `${label} ≥${min}`;
  if (max != null) return `${label} ≤${max}`;
  return label;
}

export function rangeValue(
  filters: ActorFilterValues,
  key: ActorFilterKey,
): string | number | undefined {
  if (
    key === "gender" ||
    key === "has_person" ||
    key === "has_image" ||
    key === "no_info" ||
    key === "no_image" ||
    key === "unknown_gender" ||
    key === "filmless" || // (fork)
    key === "overview_translation"
  )
    return undefined;
  const value = filters[key];
  if (typeof value === "string" || typeof value === "number") return value;
  return undefined;
}
