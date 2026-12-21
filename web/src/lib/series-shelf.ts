// (fork) 片库「系列」页签海报模式: 每个系列一行, 放不下时循环左右翻 (组件见 `components/library-shelf/`).
import type { SeriesShelfSort, SortOrder } from "@/client/types.gen";
import { formatReleaseYearMonth } from "@/lib/format-release";

/** 停在箭头区上 (或悬停等待结束后) 连续翻页的间隔. */
export const SHELF_FLIP_INTERVAL_MS = 700;

/** 每行最多取多少部: 超过的看「查看系列」; 一行显示的部数远小于它, 循环翻页够用. */
export const SHELF_ROW_FILM_LIMIT = 100;

/** 每行显示几部: 与片库海报墙同一套列数. */
export const SHELF_PER_ROW = { base: 2, xs: 3, sm: 3, md: 4, lg: 6, xl: 7 };

/** 选中一个新的排序字段时的方向: 名字从前往后, 发行日与影片数从大到小. */
export const SERIES_SHELF_DEFAULT_ORDER: Record<SeriesShelfSort, SortOrder> = {
  latest: "desc",
  name: "asc",
  count: "desc",
};

/** 翻 `delta` 部后的起点; 循环, 负数从尾部绕回. */
export function stepShelfOffset(offset: number, total: number, delta: number): number {
  if (total <= 0) return 0;
  return (((offset + delta) % total) + total) % total;
}

/** 从 `offset` 起的一行; 放得下时原样全放 (有几部放几部), 放不下时循环取满一行. */
export function shelfWindow<T>(items: readonly T[], offset: number, perRow: number): T[] {
  if (items.length <= perRow) return [...items];
  const start = stepShelfOffset(offset, items.length, 0);
  return [...items.slice(start), ...items.slice(0, start)].slice(0, perRow);
}

/** 发行时间一栏: 最早 ～ 最新 (年-月), 同月只写一个, 都缺时为空. */
export function shelfReleaseRange(
  first: string | null | undefined,
  last: string | null | undefined,
): string | null {
  const from = formatReleaseYearMonth(first);
  const to = formatReleaseYearMonth(last);
  if (from == null || to == null) return from ?? to;
  return from === to ? from : `${from} ～ ${to}`;
}
