import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { OrphanCleanupCard } from "@/components/data-usage/orphan-cleanup-card";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

const report = (dryRun: boolean) => ({
  dry_run: dryRun,
  kinds: [
    {
      kind: "series",
      total: 2,
      items: [
        { id: 1, name: "空系列甲" },
        { id: 2, name: "空系列乙" },
      ],
      truncated: false,
      unreferenced: 3,
      protected: { performer_flag: 1 },
      deleted: dryRun ? 0 : 2,
    },
  ],
  deleted_total: dryRun ? 0 : 2,
  backup: dryRun ? null : "x.bak",
  archive: dryRun ? null : "orphan.jsonl",
});

describe("OrphanCleanupCard: 先预演, 确认后才真删", () => {
  it("预演不删; 预演后点删除才发 dry_run=false", async () => {
    const bodies: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string, init?: RequestInit) => {
        const req = input instanceof Request ? input : new Request(String(input), init);
        const body = JSON.parse(await req.text());
        bodies.push(body);
        return new Response(JSON.stringify(report(body.dry_run)), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }) as typeof fetch,
    });
    const client = new QueryClient();
    await renderAt(
      "/page",
      <QueryClientProvider client={client}>
        <OrphanCleanupCard busy={false} />
      </QueryClientProvider>,
    );
    const click = async (text: string) => {
      await act(async () => {
        screen.getByText(text).click();
      });
    };
    // 预演之前删除钮不可用
    const del = screen.getByText("orphans.delete").closest("button");
    expect(del?.disabled).toBe(true);
    await click("orphans.preview");
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect((bodies[0] as { dry_run: boolean }).dry_run).toBe(true);
    expect(screen.getByTestId("orphan-report").textContent).toContain("空系列甲");
    expect(screen.getByTestId("orphan-report").textContent).toContain(
      "orphans.protect.performer_flag",
    );
    expect(del?.disabled).toBe(false);
    await click("orphans.delete");
    expect(bodies).toHaveLength(2);
    expect((bodies[1] as { dry_run: boolean }).dry_run).toBe(false);
    expect(screen.getByTestId("orphan-report").textContent).toContain("orphans.archive");
  });

  it("有任务在跑时不能删", async () => {
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <OrphanCleanupCard busy />
      </QueryClientProvider>,
    );
    expect(
      (screen.getByText("orphans.delete").closest("button") as HTMLButtonElement).disabled,
    ).toBe(true);
  });
});
