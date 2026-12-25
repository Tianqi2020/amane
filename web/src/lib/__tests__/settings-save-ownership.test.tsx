// (fork) 设置页: 一块保存失败或取消后, 同一类的另一块保存成功, 不能把前一块当成「已保存」.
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
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import i18n from "@/i18n";
import { Route } from "@/routes/settings";
import "./route-harness";

vi.mock("@/components/localized-names/name-zh-card", () => ({ NameZhCard: () => null }));
vi.mock("@/components/settings-layout/restart-pending-banner", () => ({
  RestartPendingBanner: () => null,
  useRestartFieldLabel: () => (path: string) => path,
}));
vi.mock("@/components/provenance/affected-films-card", () => ({
  AffectedFilmsCard: () => null,
  useStageLabels: () => ({}),
}));
vi.mock("@/components/schema-form/hooks", async (original) => ({
  ...(await original<object>()),
  useSchemaI18n: (path: string) => ({ label: path, description: undefined }),
}));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const SCHEMA = {
  type: "object",
  properties: {
    name_zh: {
      type: "object",
      properties: {
        cron: { type: "string" },
        mdcx_actor_url: { type: "string", "x-rebind-confirm": true },
        nfo_series: { type: "string" },
      },
    },
  },
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

/** `cron` 写成 `bad` 的保存被拒 (422), 其余照单全收. */
function serve(gate: Promise<void> = Promise.resolve()) {
  const values = { name_zh: { cron: "0 1 * * *", mdcx_actor_url: "http://a", nfo_series: "one" } };
  const patches: Record<string, unknown>[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      const path = new URL(req.url).pathname;
      if (path === "/api/config/schema") return json(SCHEMA);
      if (path === "/api/config" && req.method === "PATCH") {
        const body = (await req.json()) as { name_zh: Record<string, string> };
        patches.push(body.name_zh);
        await gate;
        if (body.name_zh.cron === "bad") {
          return json({ detail: [{ type: "value_error", loc: ["cron"], msg: "no" }] }, 422);
        }
        values.name_zh = { ...values.name_zh, ...body.name_zh };
        return json(values);
      }
      if (path === "/api/config") return json(values);
      return json({ stages: [], fields: [], total: 0, items: [] });
    }) as typeof fetch,
  });
  return patches;
}

async function open() {
  const root = createRootRoute({ component: Outlet });
  Route.update({ id: "/settings", path: "/settings", getParentRoute: () => root } as never);
  const router = createRouter({
    routeTree: root.addChildren([
      Route,
      createRoute({ getParentRoute: () => root, path: "/elsewhere", component: () => null }),
    ]),
    history: createMemoryHistory({ initialEntries: ["/settings?section=name_zh"] }),
  });
  await act(async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MantineProvider>
          <RouterProvider router={router} />
        </MantineProvider>
      </QueryClientProvider>,
    );
    await router.load();
  });
  await screen.findByDisplayValue("0 1 * * *");
  return router;
}

let router: Awaited<ReturnType<typeof open>>;
/** 提示条收起带动画, 等它走完再看. */
const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 400)));
/** 试着离开设置页; 被离开提醒拦住时地址不变. */
async function leaves() {
  await act(async () => {
    void router.navigate({ to: "/elsewhere" } as never);
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
  return router.state.location.pathname === "/elsewhere";
}

const form = (value: string) => screen.getByDisplayValue(value).closest("form") as HTMLFormElement;
const change = (from: string, to: string) =>
  fireEvent.change(screen.getByDisplayValue(from), { target: { value: to } });
const unsaved = (target: HTMLFormElement) =>
  within(target).queryByText(i18n.t("common:status.unsavedChanges")) !== null;
const submit = (target: HTMLFormElement) => act(async () => void fireEvent.submit(target));

/** 分段页: 和用户一样先点到那一段. */
const goTo = (block: string) =>
  act(async () => {
    fireEvent.click(screen.getByRole("tab", { name: (name) => name.startsWith(block) }));
  });
const block = (key: "nameZh" | "nameZhNfo") => i18n.t(`settings:layout.blocks.${key}`);

/** 另一块 (NFO 写法) 改一项并保存成功, 再回到第一块. */
async function saveOtherBlock(patches: unknown[]) {
  const before = patches.length;
  await goTo(block("nameZhNfo"));
  change("one", "two");
  const other = form("two");
  await submit(other);
  await waitFor(() => expect(patches.length).toBe(before + 1));
  await waitFor(() => expect(unsaved(other)).toBe(false));
  await goTo(block("nameZh"));
  await settle();
}

describe("设置页: 只有自己那次提交成功才算存成", () => {
  afterEach(cleanup);

  it("一块保存失败, 别的块保存成功后它仍是未保存, 输入原样, 还能再存", async () => {
    const patches = serve();
    router = await open();
    change("0 1 * * *", "bad");
    const first = form("bad");
    await submit(first);
    await waitFor(() => expect(patches.length).toBe(1));
    await saveOtherBlock(patches);
    expect(screen.getByDisplayValue("bad")).toBeTruthy();
    expect(unsaved(first)).toBe(true);
    await goTo(block("nameZhNfo"));
    expect(await leaves()).toBe(false);
    await goTo(block("nameZh"));
    await submit(first);
    await waitFor(() => expect(patches.at(-1)).toEqual({ cron: "bad" }));
  });

  it("改地址确认框点了取消, 别的块保存成功后它仍是未保存", async () => {
    const patches = serve();
    router = await open();
    change("http://a", "http://b");
    const first = form("http://b");
    await submit(first);
    fireEvent.click(await screen.findByText(i18n.t("settings:rebindConfirm.cancel")));
    await saveOtherBlock(patches);
    expect(screen.getByDisplayValue("http://b")).toBeTruthy();
    expect(unsaved(first)).toBe(true);
    expect(patches).toEqual([{ nfo_series: "two" }]);
  });

  it("点保存后马上切到别的段, 存进去之后离开不提醒", async () => {
    let answer = () => {};
    const patches = serve(new Promise<void>((resolve) => (answer = resolve)));
    router = await open();
    change("0 1 * * *", "0 2 * * *");
    await submit(form("0 2 * * *"));
    await waitFor(() => expect(patches.length).toBe(1));
    await goTo(block("nameZhNfo"));
    await act(async () => answer());
    await settle();
    expect(screen.queryByRole("img", { name: i18n.t("settings:layout.unsaved") })).toBeNull();
    expect(await leaves()).toBe(true);
  });

  it("失败后自己改对再存, 提示消失", async () => {
    const patches = serve();
    router = await open();
    change("0 1 * * *", "bad");
    const first = form("bad");
    await submit(first);
    await waitFor(() => expect(patches.length).toBe(1));
    change("bad", "0 2 * * *");
    await submit(first);
    await waitFor(() => expect(patches.at(-1)).toEqual({ cron: "0 2 * * *" }));
    await waitFor(() => expect(unsaved(first)).toBe(false));
  });
});
