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

/** 一次写入多个 search 参数 (值为 undefined 即删除), replace 历史. */
export function useSearchUpdater(): (patch: SearchBag) => void {
  return useSearchPatch();
}

/** 读取当前 search 里某个原始值 (任意路由). */
export function useRawSearchValue(key: string): unknown {
  return useRawSearch()[key];
}
