// (fork, Q629 / 清单 R-110) JavLibrary 同步在「订阅源」里; 旧地址跳过来, 下载页留一行去处.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import i18n from "@/i18n";
import { movedTo } from "@/lib/moved-pages";
import { Route as SourcesRoute } from "@/routes/feeds.sources";
import { Route as ForumRoute } from "@/routes/forum-links";
import "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
window.scrollTo = () => {};
Element.prototype.scrollTo ??= () => {};
Element.prototype.scrollIntoView ??= () => {};

const t = (key: string) => String(i18n.t(key as never));

beforeEach(async () => {
  document.body.innerHTML = "";
  await i18n.changeLanguage("zh-CN");
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(JSON.stringify({ items: [], total: 0, counts: {}, actionable: {} }), {
        headers: { "content-type": "application/json" },
      })) as typeof fetch,
  });
});

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

async function open(route: unknown, id: string, url: string) {
  const root = createRootRoute({ component: Outlet });
  const page = route as typeof ForumRoute;
  page.update({ id, path: id, getParentRoute: () => root } as never);
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  await act(async () => {
    render(
      <MantineProvider>
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
        >
          <RouterProvider router={router} />
        </QueryClientProvider>
      </MantineProvider>,
    );
    await router.load();
  });
  await settle();
  return router;
}

const panelShown = () => screen.queryByText(t("settings:sections.javlibrary_sync")) !== null;

describe("订阅源页的 JavLibrary 同步", () => {
  it("订阅源页有入口, 点开就是同步面板", async () => {
    await open(SourcesRoute, "/feeds/sources", "/feeds/sources");
    expect(panelShown()).toBe(false);
    const button = screen.queryByRole("button", { name: "JavLibrary 同步" });
    expect(button).not.toBeNull();
    fireEvent.click(button as HTMLElement);
    await settle();
    expect(panelShown()).toBe(true);
  });

  it("下载页不再有这个页签, 留一行写明挪到了哪", async () => {
    await open(ForumRoute, "/forum-links", "/forum-links");
    expect(screen.queryByRole("tab", { name: "JavLibrary 同步" })).toBeNull();
    const link = screen.queryByRole("link", { name: /订阅源/ });
    expect(link?.getAttribute("href")).toBe("/feeds/sources?panel=javlibrary");
  });

  it.each<[string, Record<string, unknown>]>([
    ["/forum-links", { tab: "javlibrary" }],
    ["/settings", { section: "javlibrary_sync" }],
  ])("旧地址 %s %o 跳到订阅源", (path, search) => {
    expect(movedTo(path, search)).toEqual({
      to: "/feeds/sources",
      search: { panel: "javlibrary" },
    });
  });

  it("订阅源的地址不再被转走", () => {
    expect(movedTo("/feeds/sources", { panel: "javlibrary" })).toBeNull();
  });
});
