// (fork) Q451 / Q458: 页面上的读取与操作失败要说出来.
import { Notifications } from "@mantine/notifications";
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import i18n from "@/i18n";
import { Route as ActorRoute } from "@/routes/actors.$actorId";
import { Route as ActorsRoute } from "@/routes/actors.index";
import { Route as CatalogRoute } from "@/routes/catalog.$kind";
import { Route as LibraryRoute } from "@/routes/libraries.$libraryId";
import { Route as ManualRoute } from "@/routes/manual";
import { Route as FilmRoute } from "@/routes/meta.$metadataId";
import { Route as SeriesGapsRoute } from "@/routes/series-gaps";
import { Route as TasksRoute } from "@/routes/tasks";
import "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
window.scrollTo = () => {};
Element.prototype.scrollTo ??= () => {};

/** 与界面同样的取文案方式; 键是拼出来的. */
const t = (key: string) => String(i18n.t(key as never));

/** ``broken`` 命中的请求回 500, 其余回空列表. */
function serve(broken: (request: Request) => boolean) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const request = input instanceof Request ? input : new Request(String(input), init);
      const failed = broken(request);
      const empty = { items: [], total: 0, stages: [], fields: [], held_types: [], paused: false };
      const body = failed ? { detail: "boom" } : { ...empty, counts: {}, sizes: {} };
      return new Response(JSON.stringify(body), {
        status: failed ? 500 : 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

/** 按 routeTree.gen 同样的 id / path 单独挂一个页面, 不带应用外壳. */
async function open(route: unknown, id: string, url: string) {
  const root = createRootRoute({ component: Outlet });
  const page = route as typeof ManualRoute;
  page.update({ id, path: id, getParentRoute: () => root } as never);
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  await act(async () => {
    render(
      <MantineProvider>
        <Notifications />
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
  document.body.innerHTML = "";
  await i18n.changeLanguage("zh-CN");
});

afterEach(cleanup);

describe("页面读取失败: 给错误和重试, 不显示成空", () => {
  it.each([
    {
      name: "系列总览",
      route: SeriesGapsRoute,
      id: "/series-gaps",
      url: "/series-gaps",
      empty: "seriesGaps:empty",
    },
    {
      name: "演员",
      route: ActorsRoute,
      id: "/actors/",
      url: "/actors",
      empty: "metadata:actors.empty",
    },
    {
      // (fork, Q451) 演员详情页: 资料与作品读不到都要说出来
      name: "演员详情 (Q451)",
      route: ActorRoute,
      id: "/actors/$actorId",
      url: "/actors/1",
      empty: "metadata:empty",
    },
    {
      name: "分类",
      route: CatalogRoute,
      id: "/catalog/$kind",
      url: "/catalog/tag",
      empty: "common:status.empty",
    },
    {
      name: "媒体库详情",
      route: LibraryRoute,
      id: "/libraries/$libraryId",
      url: "/libraries/1",
      empty: "library:notFound",
    },
    {
      name: "语义检索状态",
      route: ManualRoute,
      id: "/manual",
      url: "/manual?tab=semantic",
      empty: null,
    },
    {
      name: "影片详情",
      route: FilmRoute,
      id: "/meta/$metadataId",
      url: "/meta/1",
      empty: "metadata:notFound",
    },
  ])("$name", async ({ route, id, url, empty }) => {
    serve(() => true);
    await open(route, id, url);
    expect((await screen.findAllByText("boom")).length).toBeGreaterThan(0);
    expect(
      screen.getAllByRole("button", { name: t("common:actions.retry") }).length,
    ).toBeGreaterThan(0);
    if (empty !== null) expect(screen.queryByText(t(empty))).toBeNull();
  });
});

describe("任务页", () => {
  it("暂停失败要提示", async () => {
    serve((request) => request.method === "POST");
    await open(TasksRoute, "/tasks", "/tasks");
    const buttons = await screen.findAllByRole("button", { name: t("tasks:worker.pause") });
    await act(async () => void fireEvent.click(buttons[0]!));
    expect(await screen.findByText("boom")).toBeTruthy();
  });
});
