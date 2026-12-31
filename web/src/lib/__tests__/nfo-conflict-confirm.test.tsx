// (fork) Q456: NFO 冲突的三个按钮先确认, 确认框写番号.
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
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ConfirmHost } from "@/lib/confirm";
import { Route } from "@/routes/nfo-reviews";
import "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};
Element.prototype.scrollIntoView ??= () => {};

const item = {
  id: 7,
  metadata_id: 1,
  number: "ABC-001",
  title: null,
  field: "tags",
  nfo_value: ["a"],
  online_value: ["b"],
  status: "pending",
  choice: null,
  confidence: null,
  reason: "",
};

async function open() {
  const posts: unknown[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      if (request.method === "POST") posts.push(await request.json());
      const body =
        request.method === "POST"
          ? { organize_task_ids: [] }
          : path.endsWith("/nfo-reviews")
            ? { items: [item], total: 1 }
            : { items: [], total: 0, suspects: [] };
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: "/nfo-reviews",
    validateSearch: Route.options.validateSearch,
    component: Route.options.component,
  });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: ["/nfo-reviews?tab=nfo"] }),
  });
  await act(async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MantineProvider>
          <ConfirmHost />
          <RouterProvider router={router as never} />
        </MantineProvider>
      </QueryClientProvider>,
    );
    await router.load();
  });
  return posts;
}

describe("NFO 冲突处理", () => {
  it.each([
    ["actions.useNfo", "nfo"],
    ["actions.useOnline", "online"],
    ["actions.union", "union"],
  ])("%s 先确认", async (label, choice) => {
    const posts = await open();
    const button = await screen.findByRole("button", { name: label });
    await act(async () => {
      fireEvent.click(button);
    });
    const dialog = await screen.findByRole("dialog");
    expect(posts).toEqual([]);
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: /actions\.confirm/ }));
    });
    await waitFor(() => expect(posts).toEqual([{ choice }]));
  });
});
