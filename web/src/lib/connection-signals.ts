// (fork) 后端借 `log` 事件下发的控制事件: `data.type` 是固定名、没有 `message`, 只用来通知界面刷新某些查询, 不是日志.
// 登录与连接状态页: 登录窗口登录成功 (`connections.changed`, 后端 `connections/notify.py`) 与设置保存 (`config.updated`)
// 之后立即重新取, 不等 `hooks/use-connections.ts` 的定时轮询.
import type { QueryClient } from "@tanstack/react-query";
import { getConnectionsQueryKey, getUnattendedQueryKey } from "@/client/@tanstack/react-query.gen";
import { UI_PAIR_REQUESTED_EVENT } from "@/lib/ui-session";

const REFRESH_CONNECTIONS = new Set(["connections.changed", "config.updated"]);

/** 处理一条 `log` 事件里的控制信号; 返回 `true` 表示它是控制事件, 调用方不要把它写进日志列表. */
export function handleControlSignal(
  queryClient: QueryClient,
  data: Record<string, unknown>,
): boolean {
  const kind = data.type;
  if (typeof kind !== "string" || typeof data.message === "string") return false;
  if (kind === "ui_session.requested") {
    window.dispatchEvent(new CustomEvent(UI_PAIR_REQUESTED_EVENT, { detail: data }));
  }
  if (kind === "unattended.changed") {
    void queryClient.invalidateQueries({ queryKey: getUnattendedQueryKey() });
  }
  if (REFRESH_CONNECTIONS.has(kind)) {
    void queryClient.invalidateQueries({ queryKey: getConnectionsQueryKey() });
  }
  return true;
}
