// (fork) 两个面板把记录里的操作者写成界面上的叫法.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { FieldChanges } from "@/components/provenance/field-changes";
import { OperationLogPanel } from "@/components/undo/operation-log-panel";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

function serve(path: string, body: unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : input);
      if (url.pathname !== path) return new Response("{}", { status: 404 });
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const mount = (ui: React.ReactNode) =>
  renderAt(
    "/page",
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {ui}
    </QueryClientProvider>,
  );

const CASES = [
  ["ui", "你在界面改的"],
  ["api", "脚本或 Claude 调接口改的"],
  ["api:sync-script", "脚本或 Claude 调接口改的 (sync-script)"],
  ["api:browser-automation", "脚本或 Claude 调接口改的 (无头 / 自动化浏览器)"],
  ["api:agent", "应用内智能体改的"],
  ["user", "旧记录, 分不清是谁"],
  ["unknown", "没记到是谁"],
  ["task:7", "程序自动"],
] as const;

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

describe("操作者显示", () => {
  it.each(CASES)("接口写请求: %s", async (operator, label) => {
    serve("/api/operation-log", {
      total: 1,
      items: [
        {
          id: 1,
          at: "2026-01-01T00:00:00Z",
          operator,
          method: "POST",
          path: "/api/config",
          route: "/api/config",
          status: 200,
          request_id: "r",
          duration_ms: 1,
          client: null,
          approval: null,
        },
      ],
    });
    await mount(<OperationLogPanel />);
    expect(await screen.findByText(label)).toBeTruthy();
  });

  it.each([...CASES, [undefined, "手动"] as const])("字段改动: %s", async (operator, label) => {
    serve("/api/provenance/field-changes/1", {
      items: [
        {
          changed_at: "2026-01-01T00:00:00Z",
          field: "title",
          before: "a",
          after: "b",
          source: "manual",
          operator,
        },
      ],
    });
    await mount(<FieldChanges metadataId={1} />);
    expect(await screen.findByText(label)).toBeTruthy();
  });
});
