// (fork) Q458: 事件处理互不牵连; 导出被截断要说; 标签下拉取满.
import { notifications } from "@mantine/notifications";
import { afterEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import i18n from "@/i18n";
import { connectionManager } from "@/lib/connection";
import { USER_TAG_FACET_LIST } from "@/lib/facets";
import { downloadSavedQueryResult } from "@/lib/saved-query/download";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("实时事件", () => {
  it("一个处理函数抛错, 后面的照样收到, 错误打到控制台", () => {
    const sockets: { onmessage: ((event: { data: string }) => void) | null }[] = [];
    vi.stubGlobal(
      "WebSocket",
      class {
        static OPEN = 1;
        static CONNECTING = 0;
        readyState = 1;
        onmessage = null;
        constructor() {
          sockets.push(this);
        }
        close() {}
      },
    );
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    const second = vi.fn();
    const off = [
      connectionManager.subscribe(() => {
        throw new Error("坏了");
      }),
      connectionManager.subscribe(second),
    ];
    connectionManager.start();
    sockets[0]!.onmessage!({
      data: JSON.stringify({ type: "log", data: {}, timestamp: "2026-01-01T00:00:00Z" }),
    });
    for (const unsubscribe of off) unsubscribe();
    expect(second).toHaveBeenCalledTimes(1);
    expect(logged).toHaveBeenCalled();
  });
});

describe("导出查询结果", () => {
  it.each([
    { total: 3, notices: 1 },
    { total: 2, notices: 0 },
  ])("总行数 $total, 拿到 2 行 → 提示 $notices 条", async ({ total, notices }) => {
    await i18n.changeLanguage("zh-CN");
    URL.createObjectURL = () => "blob:x";
    URL.revokeObjectURL = () => {};
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const show = vi.spyOn(notifications, "show").mockImplementation(() => "");
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async () =>
        new Response(JSON.stringify({ columns: ["a"], rows: [[1], [2]], total }), {
          headers: { "content-type": "application/json" },
        })) as typeof fetch,
    });
    await downloadSavedQueryResult(1, "失败");
    expect(show).toHaveBeenCalledTimes(notices);
  });
});

it("用户标签下拉按后端上限取", () => {
  expect(USER_TAG_FACET_LIST.query.limit).toBe(100_000);
});
