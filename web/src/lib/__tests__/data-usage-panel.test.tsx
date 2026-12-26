// (fork) 数据占用: 首次统计写明在做什么, 再回来先显示上次结果和统计时间.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { DataUsageResponse } from "@/client/types.gen";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import i18n from "@/i18n";
import { withLibraryResults } from "@/lib/data-usage";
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

/** 只答数据占用; 页面上别的卡片的请求一直挂着. ``body`` 为 null 时占用也不答. */
function serve(body: DataUsageResponse | null) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const path = new URL(input instanceof Request ? input.url : input).pathname;
      if (body == null || path !== "/api/data-usage") return new Promise<Response>(() => {});
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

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
