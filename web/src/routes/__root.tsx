import { createRootRoute, redirect } from "@tanstack/react-router";
import { useEffect } from "react";
import { AppShellLayout } from "@/components/layout/app-shell";
import { ErrorBoundary } from "@/components/error-boundary";
import { movedTo } from "@/lib/moved-pages"; // (fork)
import { installPullRefreshGate } from "@/lib/pull-refresh";

export const Route = createRootRoute({
  // (fork) 搬过的页面: 旧地址一步转到新位置, 见 lib/moved-pages.ts.
  beforeLoad: ({ location }) => {
    const target = movedTo(location.pathname, location.search);
    if (target == null) return;
    // 目标地址来自登记表, 参数是旧地址原样带来的, 由目标页自己的 validateSearch 校验.
    throw redirect({ to: target.to, search: target.search as never, replace: true });
  },
  component: RootLayout,
});

function RootLayout() {
  // 在根上装一次: 未登录时渲染的是登录门而不是 AppShell, 那条路径也要参与下拉刷新的优先级判断.
  useEffect(() => installPullRefreshGate(), []);

  return (
    <ErrorBoundary>
      <AppShellLayout />
    </ErrorBoundary>
  );
}
