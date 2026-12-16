// (fork) 一次取全的表格在前端排序: 按列取值函数排, 数字按数值、文字按数字感知的 localeCompare, 空值恒排最后.
// 服务端分页的表不用它 (只排当前页会误导), 走接口的 sort / order 参数.
import { useCallback, useMemo, useState } from "react";

export type SortValue = string | number | boolean | null | undefined;
export type SortAccessors<T, K extends string> = Record<K, (row: T) => SortValue>;

function isEmpty(v: SortValue): v is null | undefined | "" {
  return v === null || v === undefined || v === "" || (typeof v === "number" && Number.isNaN(v));
}

function compareValues(a: SortValue, b: SortValue): number {
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
}

/** 稳定排序; `sortBy` 为空时原样返回 (保持接口给的默认顺序). */
export function sortRows<T, K extends string>(
  rows: readonly T[],
  accessors: SortAccessors<T, K>,
  sortBy: K | undefined,
  order: "asc" | "desc" | undefined,
): T[] {
  if (sortBy === undefined) return [...rows];
  const get = accessors[sortBy];
  const sign = order === "desc" ? -1 : 1;
  return rows
    .map((row, index) => ({ row, index, value: get(row) }))
    .sort((x, y) => {
      const ex = isEmpty(x.value);
      const ey = isEmpty(y.value);
      if (ex || ey) return ex === ey ? x.index - y.index : ex ? 1 : -1;
      return sign * compareValues(x.value, y.value) || x.index - y.index;
    })
    .map((e) => e.row);
}

export function useSortedRows<T, K extends string>(
  rows: readonly T[],
  accessors: SortAccessors<T, K>,
  sortBy: K | undefined,
  order: "asc" | "desc" | undefined,
): T[] {
  // accessors 在调用处是模块级常量; 放进依赖也不会多算.
  return useMemo(() => sortRows(rows, accessors, sortBy, order), [rows, accessors, sortBy, order]);
}

export interface TableSort<K extends string> {
  sortBy: K | undefined;
  order: "asc" | "desc" | undefined;
  onSort: (field: K) => void;
}

/**
 * 弹窗 / 嵌在别的页面里的小表用的排序状态 (不进地址; 页面级的表一律用 `useUrlSort`).
 * 点表头: 未选中 -> 升序, 升序 -> 降序, 降序 -> 取消.
 */
export function useLocalSort<K extends string>(): TableSort<K> {
  const [state, setState] = useState<{ sortBy: K; order: "asc" | "desc" } | undefined>(undefined);
  const onSort = useCallback((field: K) => {
    setState((prev) => {
      if (prev?.sortBy !== field) return { sortBy: field, order: "asc" };
      return prev.order === "asc" ? { sortBy: field, order: "desc" } : undefined;
    });
  }, []);
  return { sortBy: state?.sortBy, order: state?.order, onSort };
}
