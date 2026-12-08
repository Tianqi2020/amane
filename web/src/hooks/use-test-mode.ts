import { useQuery } from "@tanstack/react-query";
import { getTestModeOptions } from "@/client/@tanstack/react-query.gen";

/** 撤回任务在跑时加密轮询, 否则只低频刷新 (顶栏标记与卡片共用同一份查询). */
export function useTestModeStatus() {
  return useQuery({
    ...getTestModeOptions(),
    refetchInterval: (query) => (query.state.data?.undo_running ? 2000 : 30000),
  });
}
