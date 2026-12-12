import { useQuery } from "@tanstack/react-query";
import { getSystemAlertsOptions } from "@/client/@tanstack/react-query.gen";

/** 告警栏的兜底轮询间隔; 变化时后端还会经 WebSocket 推一条 `system.alerts`, 界面立即刷新. */
export const SYSTEM_ALERTS_POLL_MS = 30_000;

export function useSystemAlerts() {
  return useQuery({
    ...getSystemAlertsOptions(),
    refetchInterval: SYSTEM_ALERTS_POLL_MS,
  });
}
