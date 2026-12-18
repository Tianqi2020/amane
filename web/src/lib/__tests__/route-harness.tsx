// (fork) 测试用: 在内存路由里渲染 hook, 并暴露历史对象方便断言地址与历史条数.
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { MantineProvider } from "@mantine/core";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach } from "vitest";
import type { ReactNode } from "react";

afterEach(cleanup);

// jsdom 没有 matchMedia, Mantine 的配色方案管理要用.
if (typeof window.matchMedia !== "function") {
  window.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
}

export async function renderAt(initial: string, ui: ReactNode) {
  const history = createMemoryHistory({ initialEntries: [initial] });
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: "/page",
    validateSearch: (s: Record<string, unknown>) => s,
    component: () => <MantineProvider>{ui}</MantineProvider>,
  });
  const router = createRouter({ routeTree: root.addChildren([page]), history });
  await act(async () => {
    render(<RouterProvider router={router} />);
    await router.load();
  });
  return { router, history };
}
