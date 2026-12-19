import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { listSeriesCatalogsOptions } from "@/client/@tanstack/react-query.gen";
import type { SeriesListFilter } from "@/lib/series-list-filter";

export const SERIES_PAGE_SIZE = 50;

/**
 * 系列补全「总览 / 订阅」共用的取数: 筛选、排序、分页都交给接口, 一次只取当前页.
 * 翻页 / 改条件时保留上一页内容直到新结果到达, 列表不闪.
 */
export function useSeriesCatalogList(
  filter: SeriesListFilter,
  page: number,
  sortBy: "series" | "error" | "refreshed" | "subscribed" | "new" | undefined,
  order: "asc" | "desc" | undefined,
) {
  return useQuery({
    ...listSeriesCatalogsOptions({
      query: {
        ...filter.params,
        sort: sortBy ?? "default",
        order: order ?? "asc",
        limit: SERIES_PAGE_SIZE,
        offset: (page - 1) * SERIES_PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
}
