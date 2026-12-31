// (fork) 数据占用: 首次统计写明在做什么, 再回来先显示上次结果和统计时间.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { getDataUsageQueryKey } from "@/client/@tanstack/react-query.gen";
import { client as apiClient } from "@/client/client.gen";
import type { DataUsagePart, DataUsageResponse } from "@/client/types.gen";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import i18n from "@/i18n";
import { DATA_USAGE_PARTS, mergeDataUsageParts, withLibraryResults } from "@/lib/data-usage";
import { renderAt } from "./route-harness";

const usage = (locations: [string, number][]): DataUsageResponse => ({
  items: [],
  locations: locations.map(([location, total_bytes]) => ({
    location,
    label: location,
    path: `/${location}`,
    total_bytes,
    free_bytes: null,
    error: null,
  })),
  libraries_included: false,
  running_tasks: 0,
});

const item = (
  location: string,
  type: DataUsageResponse["items"][number]["type"],
): DataUsageResponse["items"][number] => ({
  key: `${location}/${type}`,
  location,
  location_label: location,
  type,
  path: `/${type}`,
  size_bytes: 1,
  file_count: 1,
  level: "protected",
  clearable: false,
  needs_idle_worker: false,
  error: null,
});

type Body = DataUsageResponse | null | "fail";
type Answer = Body | ((part: string | null) => Body);

const partResult = (
  at: number,
  totals: [number, number],
  items: DataUsageResponse["items"],
  running: number,
) => ({
  updatedAt: at,
  data: {
    ...usage([
      ["data_dir", totals[0]],
      ["log_dir", totals[1]],
    ]),
    items,
    running_tasks: running,
  },
});

/** 只答数据占用; 页面上别的卡片的请求一直挂着. 答案为 null 的那次占用请求也不答, "fail" 回 500. */
function serve(answer: Answer) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : input);
      const part = url.searchParams.get("part");
      const body = typeof answer === "function" ? answer(part) : answer;
      if (body == null || url.pathname !== "/api/data-usage")
        return new Promise<Response>(() => {});
      if (body === "fail")
        return new Response(JSON.stringify({ detail: "boom" }), {
          status: 500,
          headers: { "content-type": "application/json" },
        });
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const partKey = (part: DataUsagePart) =>
  getDataUsageQueryKey({ query: { include_libraries: false, part } });

const show = (client: QueryClient) =>
  renderAt(
    "/page",
    <QueryClientProvider client={client}>
      <DataUsagePanel />
    </QueryClientProvider>,
  );

beforeEach(() => {
  // jsdom 没有 ResizeObserver, 分段控件要用.
  window.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

describe("数据占用的加载", () => {
  it("首次写明正在统计; 离开再回来直接显示上次结果", async () => {
    const client = new QueryClient();
    serve(usage([["data_dir", 1]]));
    await show(client);
    await screen.findByTestId("usage-scanned-at");
    cleanup();

    serve(null);
    await show(client);
    expect(screen.getByTestId("usage-scanned-at")).toBeTruthy();
    expect(screen.queryByText(i18n.t("dataUsage:scanning"))).toBeNull();
    cleanup();

    await show(new QueryClient());
    expect(screen.getByText(i18n.t("dataUsage:scanning"))).toBeTruthy();
  });

  it("先到的先显示, 没到的有说明", async () => {
    serve((part) =>
      part === "small"
        ? { ...usage([["data_dir", 1]]), items: [item("data_dir", "config")] }
        : null,
    );
    await show(new QueryClient());
    const note = await screen.findByTestId("usage-pending");
    expect(note.textContent).toContain(i18n.t("dataUsage:types.series_catalog_cache.name"));
    expect(note.textContent).toContain(i18n.t("dataUsage:types.task_logs.name"));
    expect(note.textContent).toContain(i18n.t("dataUsage:parts.resources"));
    expect(note.textContent).not.toContain(i18n.t("dataUsage:parts.small"));
    expect(screen.getByText(i18n.t("dataUsage:types.config.name"))).toBeTruthy();
    expect(screen.getByText(i18n.t("dataUsage:overview.counting"))).toBeTruthy();
  });

  it("某一块出错时标出来, 其余照常显示", async () => {
    serve((part) =>
      part === "task_logs"
        ? "fail"
        : {
            ...usage([["log_dir", 0]]),
            items: part === "small" ? [item("log_dir", "app_logs")] : [],
          },
    );
    await show(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    const note = await screen.findByTestId("usage-failed");
    expect(note.textContent).toContain(i18n.t("dataUsage:types.task_logs.name"));
    expect(screen.getByText(i18n.t("dataUsage:overview.scanError"))).toBeTruthy();
    expect(screen.getByText(i18n.t("dataUsage:types.app_logs.name"))).toBeTruthy();
    expect(screen.queryByTestId("usage-pending")).toBeNull();
  });

  it("重新统计时先显示旧结果", async () => {
    const client = new QueryClient();
    serve(usage([["data_dir", 100]]));
    await show(client);
    await screen.findByText("400 B");

    serve(null);
    void client.invalidateQueries();
    await screen.findByText(i18n.t("dataUsage:rescanning"), { exact: false });
    expect(screen.getByText("400 B")).toBeTruthy();
    expect(screen.queryByTestId("usage-pending")).toBeNull();
  });

  it("本地各块没全更新时不盖掉带媒体库的结果", async () => {
    const client = new QueryClient();
    serve((part) => (part === "small" ? usage([["data_dir", 900]]) : null));
    for (const part of DATA_USAGE_PARTS)
      client.setQueryData(partKey(part), usage([["data_dir", 1]]), { updatedAt: 1000 });
    client.setQueryData(
      getDataUsageQueryKey({ query: { include_libraries: true } }),
      usage([["data_dir", 500]]),
      { updatedAt: 2000 },
    );
    await show(client);
    await waitFor(() =>
      expect(client.getQueryState(partKey("small"))?.dataUpdatedAt).toBeGreaterThan(2000),
    );
    expect(screen.getByText("500 B")).toBeTruthy();
    expect(screen.queryByText("903 B")).toBeNull();
  });

  it("各块合并后总计与条目顺序正确", () => {
    const small = partResult(
      1,
      [1, 2],
      [item("data_dir", "config"), item("data_dir", "sr_tools"), item("log_dir", "app_logs")],
      0,
    );
    small.data.item_order = [
      "data_dir/config",
      "data_dir/series_catalog_cache",
      "data_dir/sr_tools",
    ];
    const merged = mergeDataUsageParts({
      small,
      series_catalog: partResult(2, [10, 0], [item("data_dir", "series_catalog_cache")], 0),
      resources: partResult(4, [100, 0], [item("data_dir", "image_cache")], 3),
      task_logs: partResult(3, [0, 20], [item("log_dir", "task_logs")], 0),
    });
    expect(merged?.items.map((i) => i.type)).toEqual([
      "config",
      "series_catalog_cache",
      "sr_tools",
      "image_cache",
      "app_logs",
      "task_logs",
    ]);
    expect(merged?.locations.map((w) => w.total_bytes)).toEqual([111, 22]);
    expect(merged?.running_tasks).toBe(3);
  });

  it("目录部分用新结果, 媒体库部分沿用上次的", () => {
    const merged = withLibraryResults(
      usage([["data_dir", 2]]),
      usage([
        ["data_dir", 1],
        ["library:1", 5],
      ]),
    );
    expect(merged.locations.map((w) => [w.location, w.total_bytes])).toEqual([
      ["data_dir", 2],
      ["library:1", 5],
    ]);
  });
});

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });

describe("数据占用的清除", () => {
  it("请求带上打开确认框时看到的内容 (snapshots)", async () => {
    const snapshot = { undo: { through_id: 3, through_at: "2026-01-01T00:00:00Z" } };
    const records: DataUsageResponse["items"][number] = {
      ...item("data_dir", "undo_records"),
      level: "lossy",
      clearable: true,
      snapshot,
    };
    const sent: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request) => {
        const url = new URL(input.url);
        if (url.pathname === "/api/data-usage/clear") {
          sent.push(await input.json());
          return json({ results: [], freed_bytes: 0 });
        }
        if (url.pathname !== "/api/data-usage") return new Promise<Response>(() => {});
        const part = url.searchParams.get("part");
        return json({ ...usage([["data_dir", 1]]), items: part === "small" ? [records] : [] });
      }) as typeof fetch,
    });
    await show(new QueryClient());

    fireEvent.click(
      await screen.findByRole("checkbox", {
        name: i18n.t("dataUsage:types.undo_records.name"),
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: i18n.t("dataUsage:selection.clear") }));
    fireEvent.click(
      await screen.findByRole("checkbox", { name: i18n.t("dataUsage:confirm.acknowledge") }),
    );
    fireEvent.click(screen.getByRole("button", { name: i18n.t("dataUsage:confirm.confirm") }));

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      keys: ["data_dir/undo_records"],
      confirm_lossy: true,
      snapshots: { "data_dir/undo_records": snapshot },
    });
  });
});
