import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { OnlineBackfillCard } from "@/components/data-usage/online-backfill-card";
import { renderAt } from "./route-harness";

describe("OnlineBackfillCard", () => {
  it("剩多少、各站卡在哪、停下的片和原因、重试按钮", async () => {
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async () =>
        new Response(
          JSON.stringify({
            enabled: false,
            running: false,
            daily_share: null,
            remaining: 3,
            asked_today: 1,
            sites: [{ site: "javdb", remaining: 3, asked_today: 1, blocked: "budget" }],
            stopped: [{ metadata_id: 1, number: "ABC-001", reasons: { javdb: "network" } }],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        )) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <OnlineBackfillCard />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("backfill.blocked.budget")).toBeTruthy();
    expect(screen.getByText("ABC-001")).toBeTruthy();
    expect(screen.getByText("javdb: network")).toBeTruthy();
    expect(screen.getByRole("button", { name: "backfill.retry" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "backfill.start" })).toBeTruthy();
  });
});
