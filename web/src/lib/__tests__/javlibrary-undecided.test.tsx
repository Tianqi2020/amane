import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { JavlibrarySyncCard } from "@/components/javlibrary-sync/javlibrary-sync-card";
import { renderAt } from "./route-harness";

const status = vi.hoisted(() => ({ deleted_pending: 0 }));

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  javlibrarySyncStatusOptions: () => ({
    queryKey: ["jl-status"],
    queryFn: async () => ({
      enabled: true,
      include_deleted: null,
      deleted_pending: status.deleted_pending,
      deleted_total: 0,
      delete_spike: 0,
      pending_add: 0,
      pending_remove: 0,
      wanted_count: 0,
      running: false,
      write_locked: false,
      test_mode: false,
    }),
  }),
}));

async function show(pending: number) {
  status.deleted_pending = pending;
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <JavlibrarySyncCard />
    </QueryClientProvider>,
  );
  await screen.findByText(/javlibrarySync\.summary/);
}

describe("JavLibrary 同步: 删掉的片怎么处理", () => {
  it("一部都没删时不要求决定", async () => {
    await show(0);
    expect(screen.queryByText("javlibrarySync.undecided.title")).toBeNull();
  });

  it("有删掉的片时要求决定", async () => {
    await show(2);
    expect(screen.getByText("javlibrarySync.undecided.title")).toBeTruthy();
  });
});
