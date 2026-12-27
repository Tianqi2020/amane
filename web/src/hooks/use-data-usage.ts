import { useQueries, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import {
  getDataUsageOptions,
  getDataUsageQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { DataUsagePart, DataUsageResponse } from "@/client/types.gen";
import { DATA_USAGE_PARTS, mergeDataUsageParts } from "@/lib/data-usage";

// 结果在本次打开软件期间一直留着: 回到页面先显示上次的; 数据目录在后台更新, 媒体库不随进页面重扫.
const CACHING = {
  // 扫描是一遍遍历磁盘, 不轮询; 清除后与手动刷新才重取.
  staleTime: 60_000,
  gcTime: Number.POSITIVE_INFINITY,
  refetchOnWindowFocus: false,
} as const;

/**
 * 数据占用 (带媒体库): 按需统计 (可能在 NAS 上, 较慢), 和本地结果分开缓存; `enabled` 为假时不发请求.
 */
export function useLibraryDataUsage(enabled: boolean) {
  return useQuery({
    ...getDataUsageOptions({ query: { include_libraries: true } }),
    ...CACHING,
    enabled,
    refetchOnMount: false,
  });
}

function combineParts(
  results: UseQueryResult<DataUsageResponse, unknown>[],
  previous: DataUsageResponse | undefined,
) {
  // (fork) 资源那块这次还没算出来时, 先用后端记着的上一次结果 (带 measured_at 的才是旧结果).
  const fresh = results[DATA_USAGE_PARTS.indexOf("resources")];
  const borrowed = fresh?.data == null && previous?.measured_at != null ? previous : undefined;
  const parts = Object.fromEntries(
    DATA_USAGE_PARTS.map((name, at) => [
      name,
      name === "resources" && borrowed != null
        ? { data: borrowed, updatedAt: 0 }
        : { data: results[at]?.data, updatedAt: results[at]?.dataUpdatedAt ?? 0 },
    ]),
  ) as Record<DataUsagePart, { data: DataUsageResponse | undefined; updatedAt: number }>;
  const updated = results.map((r) => r.dataUpdatedAt);
  const shown = results.filter((r) => r.data != null).map((r) => r.dataUpdatedAt);
  // 有旧结果的块重新统计失败了: 显示的数里有旧的, 时间按最早的那块说.
  const stale = results.some((r) => r.data != null && r.isError);
  return {
    data: mergeDataUsageParts(parts),
    /** 还没有结果、也没出错的块. */
    pending: DATA_USAGE_PARTS.filter(
      (name, at) => parts[name].data == null && results[at]?.isError !== true,
    ),
    /** 出错且没有旧结果可显示的块. */
    failed: DATA_USAGE_PARTS.filter(
      (name, at) => parts[name].data == null && results[at]?.isError === true,
    ),
    /** (fork) 正在显示上一次的资源结果时, 那次统计的时间. */
    previousAt: borrowed?.measured_at,
    /** 每一块都有结果. */
    complete: results.every((r) => r.data != null),
    /** 显示用的统计时间: 最近一块的; 有块重新统计失败时取最早的. */
    dataUpdatedAt: stale ? Math.min(...shown) : Math.max(...updated),
    /** 最早一块的统计时间. */
    oldestUpdatedAt: Math.min(...updated),
    isFetching: results.some((r) => r.isFetching),
    /** 有结果的块正在重新统计. */
    isRefetching: results.some((r) => r.isFetching && r.data != null) || borrowed != null,
    error: results.find((r) => r.error != null)?.error ?? null,
  };
}

/** (fork) 数据目录与日志目录总是统计, 分四块取, 先算好的先给. */
export function useLocalDataUsage() {
  const queryClient = useQueryClient();
  // (fork) 本次打开软件还没有资源那块的结果时, 另要一次后端记着的上一次结果.
  const freshKey = getDataUsageQueryKey({ query: { include_libraries: false, part: "resources" } });
  const previous = useQuery({
    ...getDataUsageOptions({
      query: { include_libraries: false, part: "resources", previous: true },
    }),
    ...CACHING,
    enabled: queryClient.getQueryData(freshKey) == null,
  });
  return useQueries({
    queries: DATA_USAGE_PARTS.map((part) => ({
      ...getDataUsageOptions({ query: { include_libraries: false, part } }),
      ...CACHING,
      refetchOnMount: true,
    })),
    combine: (results) => combineParts(results, previous.data),
  });
}
