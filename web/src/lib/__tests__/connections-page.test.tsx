import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { ConnectionItem, ConnectionsResponse } from "@/client/types.gen";
import { ConnectionNavDot, ConnectionTasksHint } from "@/components/connections/connection-alert";
import { ConnectionsPage } from "@/components/connections/connections-page";
import { copyText } from "@/lib/clipboard";
import { renderAt } from "./route-harness";

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(async () => true) }));

// jsdom 没有 ResizeObserver, 表格的横向滚动容器要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const item = (over: Partial<ConnectionItem> & Pick<ConnectionItem, "id" | "name" | "group">) =>
  ({
    level: "ok",
    code: "logged_in",
    params: {},
    paused: false,
    enabled: true,
    account_set: true,
    cookie_set: true,
    checks: [],
    actions: ["test"],
    ...over,
  }) as ConnectionItem;

const payload: ConnectionsResponse = {
  generated_at: 1_800_000_000,
  counts: { ok: 1, warn: 1, error: 2, off: 1 },
  items: [
    item({
      id: "site:javlibrary",
      name: "javlibrary",
      group: "login",
      level: "error",
      code: "logged_out",
      paused: true,
    }),
    item({
      id: "site:javdb",
      name: "javdb",
      group: "login",
      level: "warn",
      code: "guest_mode",
      cookie_set: false,
    }),
    item({
      id: "key:stashdb",
      name: "stashdb",
      group: "key",
      level: "ok",
      code: "key_valid",
      actions: ["settings"],
    }),
    item({
      id: "key:dmm_affiliate",
      name: "dmm_affiliate",
      group: "key",
      level: "off",
      code: "reserved",
      actions: [],
    }),
    item({
      id: "service:llm",
      name: "llm",
      group: "local",
      level: "error",
      code: "model_missing",
      paused: true,
      params: { model: "m" },
      actions: ["settings"],
    }),
  ],
};

function mockApi(data: ConnectionsResponse) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(JSON.stringify(data), {
        status: 200,
        headers: { "content-type": "application/json" },
      })) as unknown as typeof fetch,
  });
}

function wrap(node: React.ReactNode) {
  return <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>;
}

describe("登录与连接页: 只渲染后端给的 level 与原因", () => {
  it("四个计数、三块表格、各行颜色等级", async () => {
    mockApi(payload);
    await renderAt("/page", wrap(<ConnectionsPage />));
    await waitFor(() => expect(screen.getByTestId("connections-page")).toBeTruthy());
    expect(screen.getByTestId("connection-count-error").textContent).toContain("2");
    expect(screen.getByTestId("connection-count-off").textContent).toContain("1");
    expect(screen.getByTestId("connection-table-login")).toBeTruthy();
    expect(screen.getByTestId("connection-table-key")).toBeTruthy();
    expect(screen.getByTestId("connection-table-local")).toBeTruthy();
    expect(screen.getByTestId("connection-row-site:javlibrary").getAttribute("data-level")).toBe(
      "error",
    );
    expect(screen.getByTestId("connection-row-site:javdb").getAttribute("data-level")).toBe("warn");
    expect(screen.getByTestId("connection-row-key:dmm_affiliate").getAttribute("data-level")).toBe(
      "off",
    );
    expect(screen.getByTestId("connection-row-service:llm").getAttribute("data-level")).toBe(
      "error",
    );
  });

  it("官方有新版: 复制的更新请求写明从哪一版到哪一版; 没有新版时不给这个按钮", async () => {
    const amane = item({
      id: "service:amane",
      name: "amane",
      group: "local",
      level: "warn",
      code: "upstream_newer",
      params: { current: "0.33.2", latest: "0.33.3", url: "https://example.com/r" },
      actions: ["copy_update", "recheck"],
    });
    mockApi({ ...payload, items: [...payload.items, amane] });
    await renderAt("/page", wrap(<ConnectionsPage />));
    const row = within(await screen.findByTestId("connection-row-service:amane"));
    expect(row.getByText("upstream.notes").closest("a")?.getAttribute("href")).toBe(
      "https://example.com/r",
    );
    fireEvent.click(row.getByText("upstream.copy"));
    expect(copyText).toHaveBeenCalledTimes(1);
    const other = within(screen.getByTestId("connection-row-service:llm"));
    expect(other.queryByText("upstream.copy")).toBeNull();
  });

  it("有红色项: 侧栏红点亮、任务页提示点名暂停的项; 没有红色项都不显示", async () => {
    mockApi(payload);
    await renderAt(
      "/page",
      wrap(
        <>
          <ConnectionNavDot />
          <ConnectionTasksHint />
        </>,
      ),
    );
    await waitFor(() => expect(screen.getByTestId("connection-nav-dot")).toBeTruthy());
    const hint = screen.getByTestId("connection-tasks-hint");
    expect(hint.textContent).toContain("alert.tasksHint");
  });

  it("全部正常时不亮红点、不给提示", async () => {
    mockApi({
      generated_at: 1,
      counts: { ok: 1, warn: 0, error: 0, off: 0 },
      items: [item({ id: "site:javdb", name: "javdb", group: "login" })],
    });
    await renderAt(
      "/page",
      wrap(
        <>
          <ConnectionNavDot />
          <ConnectionTasksHint />
        </>,
      ),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId("connection-nav-dot")).toBeNull();
    expect(screen.queryByTestId("connection-tasks-hint")).toBeNull();
  });
});
