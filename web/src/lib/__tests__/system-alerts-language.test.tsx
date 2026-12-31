// (fork) 同番号提醒的版本说明跟界面语言走.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SystemAlertsBanner } from "@/components/layout/system-alerts-banner";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const ALERT = {
  key: "scan_only_duplicates:1",
  code: "scan_only_duplicates",
  severity: "warning",
  params: { library: "L", count: "1", detail: "中文清单", detail_en: "english list" },
};

describe("同番号提醒", () => {
  it.each([
    ["zh-CN", "中文清单", "english list"],
    ["en", "english list", "中文清单"],
  ])("%s 界面", async (language, shown, hidden) => {
    await i18n.changeLanguage(language);
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async () =>
        new Response(JSON.stringify({ items: [ALERT] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        })) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SystemAlertsBanner />
      </QueryClientProvider>,
    );
    expect(await screen.findByText((text) => text.includes(shown))).toBeTruthy();
    expect(screen.queryByText((text) => text.includes(hidden))).toBeNull();
  });
});

describe("升级前的 115 整理任务被取消 (R-94)", () => {
  it("标题和正文写明个数与去处", async () => {
    await i18n.changeLanguage("zh-CN");
    const alert = {
      ...ALERT,
      key: "cloud115_apply_stale",
      code: "cloud115_apply_stale",
      params: { count: "2" },
    };
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async () =>
        new Response(JSON.stringify({ items: [alert] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        })) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SystemAlertsBanner />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByText(i18n.t("common:systemAlerts.cloud115ApplyStale.title")),
    ).toBeTruthy();
    expect(screen.getByText((text) => text.includes("取消了 2 个"))).toBeTruthy();
  });
});
