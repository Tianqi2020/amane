// (fork) 定时任务列表: 停用的不显示下次执行时间, 旧的 UTC 表达式标明 UTC.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SchedulesPage } from "@/components/schedule/schedules-page";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const schedule = (id: number, over: Record<string, unknown>) => ({
  id,
  name: `计划${id}`,
  cron: "0 4 * * 1",
  cron_local: true,
  task_type: "cleanup",
  payload: { type: "cleanup" },
  enabled: true,
  last_run: null,
  next_run: "2026-01-05T04:00:00Z",
  ...over,
});

describe("定时任务列表", () => {
  it("停用写「已停用」; UTC 口径的表达式带 UTC", async () => {
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string) => {
        const path = new URL(input instanceof Request ? input.url : input).pathname;
        if (path !== "/api/schedules") return new Promise<Response>(() => {});
        return new Response(
          JSON.stringify({ items: [schedule(1, { enabled: false, cron_local: false })] }),
          { headers: { "content-type": "application/json" } },
        );
      }) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SchedulesPage />
      </QueryClientProvider>,
    );
    await screen.findByText(i18n.t("schedules:labels.disabled"));
    expect(screen.getByText("0 4 * * 1 (UTC)")).toBeTruthy();
    expect(document.body.textContent).not.toContain(i18n.t("schedules:labels.nextRun"));
  });
});
