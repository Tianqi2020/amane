// (fork) 按程序的真实挂法 (AppRoot + 真路由) 测: 提示里可以放路由链接; 出错时不白屏.
import { notifications } from "@mantine/notifications";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { client as apiClient } from "@/client/client.gen";
import { AppRoot } from "@/components/app-root";
import { FacetDedupButton } from "@/components/metadata/facet-dedup-button";
import { queryClient } from "@/lib/query-client";

// jsdom 没有 matchMedia, Mantine 要用.
window.matchMedia ??= ((query: string) => ({
  matches: false,
  media: query,
  onchange: null,
  addEventListener: () => {},
  removeEventListener: () => {},
  addListener: () => {},
  removeListener: () => {},
  dispatchEvent: () => false,
})) as typeof window.matchMedia;
window.scrollTo = () => {};

afterEach(() => {
  act(() => notifications.clean());
  cleanup();
  queryClient.clear();
  vi.restoreAllMocks();
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

async function open(component: () => ReactNode) {
  // 探活走全局 fetch, 生成的客户端用它自己配的 fetch.
  vi.spyOn(globalThis, "fetch").mockImplementation(async () => json({}));
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () => json({ id: 1 }, 202)) as typeof fetch,
  });
  const root = createRootRoute();
  const page = createRoute({ getParentRoute: () => root, path: "/page", component });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: ["/page"] }),
  });
  await act(async () => {
    render(<AppRoot router={router} />);
  });
  await waitFor(() => expect(screen.getByText("页面内容")).toBeTruthy());
  return router;
}

describe("AppRoot", () => {
  it("「查找重复」提交后提示里的链接能显示, 界面还在", async () => {
    await open(() => (
      <div>
        页面内容
        <FacetDedupButton kind="studio" />
      </div>
    ));
    await act(async () => {
      fireEvent.click(await screen.findByText("dedup.find"));
    });
    const link = await screen.findByText("dedup.openReviews");
    expect(link.closest("a")?.getAttribute("href")).toContain("/nfo-reviews");
    expect(screen.getByText("页面内容")).toBeTruthy();
  });

  it("页面区之外出错 → 显示「重新载入」而不是空白", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    await open(() => <div>页面内容</div>);
    function Boom(): never {
      throw new Error("boom");
    }
    await act(async () => {
      notifications.show({ message: <Boom /> });
    });
    expect(await screen.findByText("errorBoundary.reload")).toBeTruthy();
    expect(screen.getByText("boom")).toBeTruthy();
  });
});
