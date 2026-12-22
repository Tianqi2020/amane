import { useIsFetching, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { useLatestRef } from "@/hooks/use-latest-ref";

/** 翻页回调; 自动退回末页时带 `replace`, 页码存于网址的列表据此替换历史记录而不是新增. */
export type PageChange = (page: number, options?: { replace: boolean }) => void;

/** 请求全部结束后再等待的时长: 列表挂载与换条件的瞬间, 新请求尚未发出, 总页数还不可信. */
const SETTLE_MS = 250;

/**
 * 页码大于总页数时退回末页 (fork): 末页的条目被处理完、或网址里的页码过大时, 列表不留空页.
 * 总页数在加载期间为 0 或 1, 因此只在没有进行中的请求、且没有失败的请求时判定.
 */
export function usePageInRange(page: number, totalPages: number, onChange: PageChange): void {
  const queryClient = useQueryClient();
  const fetching = useIsFetching();
  const latestOnChange = useLatestRef(onChange);
  const lastPage = Math.max(1, totalPages);

  useEffect(() => {
    if (page <= lastPage || fetching > 0) return;
    const timer = window.setTimeout(() => {
      const failed = queryClient
        .getQueryCache()
        .findAll({ type: "active" })
        .some((query) => query.state.status === "error");
      if (!failed) latestOnChange.current(lastPage, { replace: true });
    }, SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [page, lastPage, fetching, queryClient, latestOnChange]);
}
