// (fork) 系列补全「总览 / 订阅」两个列表共用的筛选状态: 全部存进地址, 刷新或从详情返回后不丢.
// 筛选在接口层做 (见 `GET /series-catalogs`), 前端只传参数、按页取.
import { useCallback, useMemo } from "react";
import { z } from "zod";
import type { ListSeriesCatalogsData } from "@/client/types.gen";
import type { TriState } from "@/components/common/tri-state-segment";
import { useRawSearchValue, useSearchUpdater } from "@/lib/url-state";

export const SERIES_KINDS = [
  "original",
  "edition",
  "unsure",
  "reissue",
  "split",
  "compilation",
] as const;
export type SeriesKind = (typeof SERIES_KINDS)[number];

/** 默认勾选: 藏起重发 / 分割版 / 合集; 「拿不准」可能是正片, 不藏. */
export const DEFAULT_SERIES_KINDS: readonly SeriesKind[] = ["original", "edition", "unsure"];

export const SERIES_GAPS = ["has_gap", "complete"] as const;
export type SeriesGap = (typeof SERIES_GAPS)[number];

/** 列表页路由 `validateSearch` 里并入的筛选参数. 缺省 = 不筛 (种类缺省 = 默认勾选). */
export const seriesFilterSearchShape = {
  // 纯数字的搜索词 (DMM 系列 ID) 会被默认解析器读成数字, 一并收下转回字符串.
  q: z.union([z.string(), z.number()]).transform(String).optional().catch(undefined),
  /** 种类, 逗号分隔; 缺省 = 默认勾选. */
  kinds: z.string().optional().catch(undefined),
  gap: z.enum(SERIES_GAPS).optional().catch(undefined),
  // 地址里写 `sub=true` / `sub=false`: 默认的查询串解析器会把它们解析成布尔值, 所以 schema 用布尔.
  sub: z.boolean().optional().catch(undefined),
  new: z.boolean().optional().catch(undefined),
  err: z.boolean().optional().catch(undefined),
};

/** 地址里的种类串 → 有效且按固定顺序的种类; 空或全无效时回到默认. */
export function parseKinds(raw: unknown): SeriesKind[] {
  if (typeof raw !== "string") return [...DEFAULT_SERIES_KINDS];
  const wanted = new Set(raw.split(","));
  const kinds = SERIES_KINDS.filter((kind) => wanted.has(kind));
  return kinds.length > 0 ? kinds : [...DEFAULT_SERIES_KINDS];
}

function sameKinds(a: readonly SeriesKind[], b: readonly SeriesKind[]): boolean {
  return a.length === b.length && a.every((kind) => b.includes(kind));
}

function triState(raw: unknown): TriState | undefined {
  if (raw === true || raw === "true") return "true";
  if (raw === false || raw === "false") return "false";
  return undefined;
}

function toUrl(value: TriState | undefined): boolean | undefined {
  return value === undefined ? undefined : value === "true";
}

function asBool(value: TriState | undefined): boolean | undefined {
  return value === undefined ? undefined : value === "true";
}

export interface SeriesListFilter {
  q: string;
  kinds: SeriesKind[];
  gap: SeriesGap | undefined;
  sub: TriState | undefined;
  hasNew: TriState | undefined;
  hasError: TriState | undefined;
  /** 与默认状态不同 (有任何条件生效). */
  active: boolean;
  setQuery: (q: string) => void;
  setKinds: (kinds: SeriesKind[]) => void;
  setGap: (gap: SeriesGap | undefined) => void;
  setSub: (value: TriState | undefined) => void;
  setHasNew: (value: TriState | undefined) => void;
  setHasError: (value: TriState | undefined) => void;
  clear: () => void;
  /** `GET /series-catalogs` 的筛选参数 (不含排序与分页). */
  params: NonNullable<ListSeriesCatalogsData["query"]>;
}

export function useSeriesListFilter(): SeriesListFilter {
  const patch = useSearchUpdater();
  const rawQ = useRawSearchValue("q");
  const rawKinds = useRawSearchValue("kinds");
  const rawGap = useRawSearchValue("gap");
  const rawSub = useRawSearchValue("sub");
  const rawNew = useRawSearchValue("new");
  const rawErr = useRawSearchValue("err");
  const q = typeof rawQ === "string" ? rawQ : typeof rawQ === "number" ? String(rawQ) : "";
  const kinds = useMemo(() => parseKinds(rawKinds), [rawKinds]);
  const gap = SERIES_GAPS.find((g) => g === rawGap);
  const sub = triState(rawSub);
  const hasNew = triState(rawNew);
  const hasError = triState(rawErr);
  // 改任何条件都回到第 1 页.
  const set = useCallback(
    (next: Record<string, unknown>) => patch({ ...next, page: undefined }),
    [patch],
  );
  const setKinds = useCallback(
    (next: SeriesKind[]) => {
      // 至少留一种, 否则列表恒空; 取消最后一种当作没点.
      if (next.length === 0) return;
      const ordered = SERIES_KINDS.filter((kind) => next.includes(kind));
      set({ kinds: sameKinds(ordered, DEFAULT_SERIES_KINDS) ? undefined : ordered.join(",") });
    },
    [set],
  );
  const params = useMemo(
    () => ({
      q: q.trim() === "" ? undefined : q.trim(),
      kinds,
      gap,
      subscribed: asBool(sub),
      has_new: asBool(hasNew),
      has_error: asBool(hasError),
    }),
    [q, kinds, gap, sub, hasNew, hasError],
  );
  return {
    q,
    kinds,
    gap,
    sub,
    hasNew,
    hasError,
    active:
      q.trim() !== "" ||
      !sameKinds(kinds, DEFAULT_SERIES_KINDS) ||
      gap !== undefined ||
      sub !== undefined ||
      hasNew !== undefined ||
      hasError !== undefined,
    setQuery: (value) => set({ q: value.trim() === "" ? undefined : value }),
    setKinds,
    setGap: (value) => set({ gap: value }),
    setSub: (value) => set({ sub: toUrl(value) }),
    setHasNew: (value) => set({ new: toUrl(value) }),
    setHasError: (value) => set({ err: toUrl(value) }),
    clear: () =>
      set({
        q: undefined,
        kinds: undefined,
        gap: undefined,
        sub: undefined,
        new: undefined,
        err: undefined,
      }),
    params,
  };
}
