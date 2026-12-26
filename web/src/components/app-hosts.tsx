// (fork) 全局的提示与确认框容器, 只从这里挂 (ui-lint 规则 host-outside-router).
// 它们渲染的内容可能带路由链接, 所以进了路由后必须挂在路由上下文里面 (`RouterHosts` 作 router 的 InnerWrap);
// 挂在 RouterProvider 外面时, 链接拿不到路由器, 整个界面白屏.
import { Notifications } from "@mantine/notifications";
import type { ReactNode } from "react";

import { ConfirmHost } from "@/lib/confirm";

export function AppHosts() {
  return (
    <>
      <Notifications position="top-right" />
      <ConfirmHost />
    </>
  );
}

export function RouterHosts({ children }: { children: ReactNode }) {
  return (
    <>
      <AppHosts />
      {children}
    </>
  );
}
