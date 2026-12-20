import { useQuery } from "@tanstack/react-query";
import { getConnectionsOptions } from "@/client/@tanstack/react-query.gen";

/** 状态页与侧栏红点共用的轮询间隔; 后端对本机服务的探测另有 60 秒缓存, 轮询不会反复打服务. */
export const CONNECTIONS_POLL_MS = 60_000;

export function useConnections() {
  return useQuery({
    ...getConnectionsOptions(),
    refetchInterval: CONNECTIONS_POLL_MS,
  });
}

/** 红色 (现在用不了) 的项数; 侧栏「设置」旁的红点与顶栏提示据此显示. */
export function useConnectionErrorCount(): number {
  const { data } = useConnections();
  return data?.counts.error ?? 0;
}
