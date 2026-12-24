import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { BrowserBackendName, BrowserBackendReportResponse } from "@/client/types.gen";
import { BrowserBackendPanel } from "@/components/network-check/browser-backend-panel";
import { renderAt } from "./route-harness";

const REPORTED: BrowserBackendName[] = ["patchright", "camoufox", "bsk", "solver"];

async function shown(selected: BrowserBackendName[]): Promise<string[]> {
  const report: BrowserBackendReportResponse = {
    selected,
    items: REPORTED.map((backend) => ({ backend, available: true, detail: "", browsers: [] })),
  };
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(JSON.stringify(report), {
        status: 200,
        headers: { "content-type": "application/json" },
      })) as unknown as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <BrowserBackendPanel />
    </QueryClientProvider>,
  );
  const names = await screen.findAllByText(/^(Patchright|Camoufox|BrowserSkill|Solver)$/);
  return names.map((node) => node.textContent);
}

describe("浏览器后端: 按设置的顺位排, 没选用的在最后", () => {
  it.each<[BrowserBackendName[], string[]]>([
    [
      ["solver", "patchright", "camoufox"],
      ["Solver", "Patchright", "Camoufox", "BrowserSkill"],
    ],
    [["bsk"], ["BrowserSkill", "Patchright", "Camoufox", "Solver"]],
    [[], ["Patchright", "Camoufox", "BrowserSkill", "Solver"]],
  ])("%j", async (selected, expected) => {
    expect(await shown(selected)).toEqual(expected);
  });
});
