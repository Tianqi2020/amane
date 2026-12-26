// (fork) 依赖项页: 设置改了没存, 切到别的页签后离开仍要提醒.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { DependencyPage } from "@/components/dependencies/dependency-page";
import { useUnsavedGuard } from "@/hooks/use-unsaved-guard";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

function Dirty() {
  useUnsavedGuard(true);
  return <span>改过的设置</span>;
}

describe("依赖项页的离开提醒", () => {
  it("切到状态页签后离开仍被拦住", async () => {
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (() => new Promise<Response>(() => {})) as typeof fetch, // 只看页签, 数据一直在读
    });
    const root = createRootRoute({ component: Outlet });
    const settings = createRoute({
      getParentRoute: () => root,
      path: "/settings",
      validateSearch: (search: Record<string, unknown>) => search,
      component: () => <DependencyPage settings={<Dirty />} />,
    });
    const router = createRouter({
      routeTree: root.addChildren([
        settings,
        createRoute({ getParentRoute: () => root, path: "/elsewhere", component: () => null }),
      ]),
      history: createMemoryHistory({
        initialEntries: ["/settings?section=dependencies&tab=settings"],
      }),
    });
    await act(async () => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MantineProvider>
            <ConfirmHost />
            <RouterProvider router={router} />
          </MantineProvider>
        </QueryClientProvider>,
      );
      await router.load();
    });
    await screen.findByText("改过的设置");
    await act(async () => {
      fireEvent.click(screen.getByRole("tab", { name: i18n.t("dependencies:tabs.log") }));
    });
    expect((router.state.location.search as { tab?: string }).tab).toBe("log");
    await act(async () => {
      void router.navigate({ to: "/elsewhere" } as never);
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(router.state.location.pathname).toBe("/settings");
    // 确认框还开着就结束的话, React 排着的更新会在 jsdom 撤掉之后才跑 (window is not defined)
    await act(async () => {
      cleanup();
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
  });
});
