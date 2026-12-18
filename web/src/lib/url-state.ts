// (fork) 列表页的页码 / 状态 / 子视图存进 URL search: 后退或刷新后回到原位.
// 默认值不写进地址; 一律 replace, 不往历史里塞每次翻页. 参数须在所在路由的 validateSearch 里声明.
import { useNavigate, useSearch } from "@tanstack/react-router";
import { useCallback } from "react";

type SearchBag = Record<string, unknown>;

function useSearchPatch() {
  const navigate = useNavigate();
  return useCallback(
    (patch: SearchBag) => {
      void navigate({
        search: ((prev: SearchBag) => {
          const next: SearchBag = { ...prev };
          for (const [k, v] of Object.entries(patch)) {
            if (v === undefined) delete next[k];
            else next[k] = v;
          }
          return next;
        }) as never,
        replace: true,
      });
    },
    [navigate],
  );
}

function useRawSearch(): SearchBag {
  return useSearch({ strict: false }) as SearchBag;
}

/** 页码 (从 1 起): 第 1 页不写进地址. */
export function useUrlPage(key = "page"): [number, (page: number) => void] {
  const raw = useRawSearch()[key];
  const patch = useSearchPatch();
  const n = typeof raw === "number" ? raw : Number(raw);
  const page = Number.isInteger(n) && n >= 1 ? n : 1;
  const setPage = useCallback(
    (p: number) => patch({ [key]: p <= 1 ? undefined : p }),
    [patch, key],
  );
  return [page, setPage];
}

/** 枚举型筛选 / 子视图: 默认值不写进地址; 切换时一并清掉页码. */
export function useUrlEnum<T extends string>(
  key: string,
  values: readonly T[],
  fallback: T,
  pageKey = "page",
): [T, (value: T) => void] {
  const raw = useRawSearch()[key];
  const patch = useSearchPatch();
  const value = values.find((v) => v === raw) ?? fallback;
  const setValue = useCallback(
    (v: T) => patch({ [key]: v === fallback ? undefined : v, [pageKey]: undefined }),
    [patch, key, fallback, pageKey],
  );
  return [value, setValue];
}

/** 布尔开关 (展开 / 收起之类): 为真时地址里写 `key=1`, 为假时不写; 一律 replace. */
export function useUrlFlag(key: string): [boolean, (value: boolean) => void] {
  const raw = useRawSearch()[key];
  const patch = useSearchPatch();
  const value = raw === 1 || raw === "1" || raw === true || raw === "true";
  const setValue = useCallback((v: boolean) => patch({ [key]: v ? 1 : undefined }), [patch, key]);
  return [value, setValue];
}

/** 一次写入多个 search 参数 (值为 undefined 即删除), replace 历史. */
export function useSearchUpdater(): (patch: SearchBag) => void {
  return useSearchPatch();
}

/** 读取当前 search 里某个原始值 (任意路由). */
export function useRawSearchValue(key: string): unknown {
  return useRawSearch()[key];
}

export type UrlSortOrder = "asc" | "desc";

export interface UrlSort<K extends string> {
  sortBy: K | undefined;
  order: UrlSortOrder | undefined;
  /** 点表头: 未选中 -> 升序, 升序 -> 降序, 降序 -> 取消 (回到默认顺序); 同时回到第 1 页. */
  onSort: (field: K) => void;
}

/**
 * 表头排序状态存进 URL (`sort` / `order`): 默认 (未排序) 不写进地址; 地址里不在 `fields` 里的值一律忽略.
 * 同一页有多张表时用 `sortKey` / `orderKey` 区分.
 */
export function useUrlSort<K extends string>(
  fields: readonly K[],
  keys: { sortKey?: string; orderKey?: string; pageKey?: string } = {},
): UrlSort<K> {
  const { sortKey = "sort", orderKey = "order", pageKey = "page" } = keys;
  const bag = useRawSearch();
  const patch = useSearchPatch();
  const sortBy = fields.find((f) => f === bag[sortKey]);
  const order: UrlSortOrder | undefined =
    sortBy === undefined ? undefined : bag[orderKey] === "desc" ? "desc" : "asc";
  const onSort = useCallback(
    (field: K) => {
      if (sortBy !== field) {
        patch({ [sortKey]: field, [orderKey]: undefined, [pageKey]: undefined });
      } else if (order === "asc") {
        patch({ [sortKey]: field, [orderKey]: "desc", [pageKey]: undefined });
      } else {
        patch({ [sortKey]: undefined, [orderKey]: undefined, [pageKey]: undefined });
      }
    },
    [patch, sortBy, order, sortKey, orderKey, pageKey],
  );
  return { sortBy, order, onSort };
}
