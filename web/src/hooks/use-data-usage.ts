import { useQuery } from "@tanstack/react-query";
import { getDataUsageOptions } from "@/client/@tanstack/react-query.gen";

/**
 * 数据占用: 数据目录与日志目录总是统计; 媒体库按需统计 (可能在 NAS 上, 较慢).
 * 两份查询分开缓存, 打开页面不会等媒体库; `enabled` 为假时不发请求.
 * 结果在本次打开软件期间一直留着: 回到页面先显示上次的; 数据目录在后台更新, 媒体库不随进页面重扫.
 */
export function useDataUsage(includeLibraries: boolean, enabled: boolean) {
  return useQuery({
    ...getDataUsageOptions({ query: { include_libraries: includeLibraries } }),
    enabled,
    // 扫描是一遍遍历磁盘, 不轮询; 清除后与手动刷新才重取.
    staleTime: 60_000,
    gcTime: Number.POSITIVE_INFINITY,
    refetchOnMount: !includeLibraries,
    refetchOnWindowFocus: false,
  });
}
