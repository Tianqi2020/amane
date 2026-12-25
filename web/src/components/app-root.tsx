// (fork) 应用的根: 登录门与路由. 从 main.tsx 挪出来, 让测试能原样挂载它 (main.tsx 一加载就渲染).
import { Center, Loader, MantineProvider, v8CssVariablesResolver } from "@mantine/core";
import { QueryClientProvider } from "@tanstack/react-query";
import { type AnyRouter, RouterProvider } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";

import { AppHosts, RouterHosts } from "@/components/app-hosts";
import { LoginGate } from "@/components/auth/login-gate";
import { ErrorBoundary } from "@/components/error-boundary";
import { apiFetch, AUTH_EXPIRED_EVENT } from "@/lib/api-token";
import { queryClient } from "@/lib/query-client";
import { shellEnvironment, shellSwitchServer } from "@/lib/shell";
import { useUIStore } from "@/stores/ui";
import { theme } from "@/theme";

/** 认证经 HttpOnly cookie: 挂载时探活 /api/system/desktop 判断 cookie 是否有效,
 * 之后任何请求 401 (cookie 过期/被重置) 由 apiFetch 发事件切换回登录门.
 *
 * 壳内不显示登录门: 未认证时跳回壳的服务器页一次, 用户从那里返回后仍留在登录门
 * (理由见 docs/dev/android.md). */
export function AppRoot({ router }: { router: AnyRouter }) {
  const colorScheme = useUIStore((s) => s.theme);
  const [authed, setAuthed] = useState<boolean | null>(null);
  const shell = shellEnvironment() !== null;
  const redirectedToSetup = useRef(false);

  useEffect(() => {
    const onExpired = () => setAuthed(false);
    window.addEventListener(AUTH_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, onExpired);
  }, []);

  // 每次页面加载只跳转一次, 用户从服务器页返回后不再跳转.
  useEffect(() => {
    if (authed !== false || !shell || redirectedToSetup.current) return;
    redirectedToSetup.current = true;
    shellSwitchServer();
  }, [authed, shell]);

  // 挂载探活: cookie 有效则直接进入应用, 无 cookie 则等登录门引导.
  useEffect(() => {
    let alive = true;
    void apiFetch("/api/system/desktop")
      .then((resp) => {
        if (alive) setAuthed(resp.ok);
      })
      .catch(() => {
        if (alive) setAuthed(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  return (
    <MantineProvider
      theme={theme}
      cssVariablesResolver={v8CssVariablesResolver}
      forceColorScheme={colorScheme === "auto" ? undefined : colorScheme}
      defaultColorScheme={colorScheme}
    >
      {/* 最外层兜底: 页面区之外 (提示、外壳) 抛错时给「重新载入」, 不白屏. */}
      <ErrorBoundary reload>
        {authed === true ? (
          <QueryClientProvider client={queryClient}>
            <RouterProvider router={router} InnerWrap={RouterHosts} />
          </QueryClientProvider>
        ) : (
          <>
            <AppHosts />
            {authed === null ? (
              <Center h="var(--amane-vh)">
                <Loader size="sm" />
              </Center>
            ) : (
              <LoginGate onAuthed={() => setAuthed(true)} />
            )}
          </>
        )}
      </ErrorBoundary>
    </MantineProvider>
  );
}
