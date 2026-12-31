// (fork, Q456) 任务页按筛选批量: 确认框显示条数, 提交的就是这一批 id.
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
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { Route as TasksRoute } from "@/routes/tasks";
import "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
window.scrollTo = () => {};
Element.prototype.scrollTo ??= () => {};

const t = (key: string, options?: Record<string, unknown>) =>
  String(i18n.t(key as never, options as never));

const posts: unknown[] = [];

function serve() {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const request = input instanceof Request ? input : new Request(String(input), init);
      let body: unknown = { items: [], total: 0, held_types: [], paused: false, counts: {} };
      if (request.url.includes("/tasks/batch/scope")) body = { ids: [3, 4] };
      else if (request.method === "POST") {
        posts.push(JSON.parse(await request.text()));
        body = { affected: 2 };
      }
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

async function open() {
  const root = createRootRoute({ component: Outlet });
  const page = TasksRoute;
  page.update({ id: "/tasks", path: "/tasks", getParentRoute: () => root } as never);
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: ["/tasks?view=tasks"] }),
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
}

beforeEach(async () => {
  posts.length = 0;
  document.body.innerHTML = "";
  await i18n.changeLanguage("zh-CN");
  serve();
});

describe("任务页按筛选批量", () => {
  it("确认框显示条数, 提交带同一批 id", async () => {
    await open();
    const [button] = await screen.findAllByRole("button", { name: t("tasks:toolbar.cancel") });
    await act(async () => {
      fireEvent.click(button!);
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(vi.mocked(confirm).mock.calls[0]?.[0].message).toBe(
      t("tasks:confirm.cancelFilterMessage", { count: 2 }),
    );
    expect(vi.mocked(confirm).mock.calls[0]?.[0].message).toContain("2");
    expect(posts).toEqual([{ action: "cancel", status: ["queued", "running"], seen_ids: [3, 4] }]);
  });
});
