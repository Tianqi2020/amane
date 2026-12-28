import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DiffSection } from "@/components/javlibrary-sync/diff-section";
import { renderAt } from "./route-harness";

const state = vi.hoisted(() => ({ readAt: null as string | null, sent: [] as unknown[] }));

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  javlibraryDiffsOptions: () => ({
    queryKey: ["jl-diffs", state.readAt],
    queryFn: async () => ({
      cloud_read_at: state.readAt,
      total: state.readAt ? 1 : 0,
      pending_total: 0,
      counts: { owned_cloud_only: state.readAt ? 1 : 0 },
      items: state.readAt
        ? [
            {
              number: "ABC-001",
              category: "owned_cloud_only",
              local: { owned: false, watched: false, wanted: false },
              cloud: { owned: true, watched: false, wanted: false },
              notes: [],
              skipped: false,
              actions: ["to_cloud", "want", "ignore"],
            },
          ]
        : [],
    }),
  }),
  decideDiffsMutation: () => ({
    mutationFn: async (variables: unknown) => {
      state.sent.push(variables);
      return { batch_id: "b", recorded: 1, pending: 0, not_applicable: 0 };
    },
  }),
}));

async function show(readAt: string | null) {
  state.readAt = readAt;
  state.sent = [];
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <DiffSection />
    </QueryClientProvider>,
  );
}

// jsdom 没有 ResizeObserver (分段控件与表格要用).
vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

describe("JavLibrary 差异", () => {
  it("没读过账号时说明还没读过", async () => {
    await show(null);
    expect(await screen.findByText("javlibrarySync.neverRead")).toBeTruthy();
  });

  it("账号拥有而本地没有的, 选中后三选一", async () => {
    await show("2026-12-28T00:00:00Z");
    fireEvent.click(await screen.findByRole("checkbox", { name: /selectRow/ }));
    expect(
      screen.getByRole("button", { name: "javlibrarySync.diffs.action.to_cloud" }),
    ).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("button", { name: "javlibrarySync.diffs.action.choose" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "javlibrarySync.diffs.choose.confirm" }),
    );
    await waitFor(() => expect(state.sent).toHaveLength(1));
    expect(state.sent[0]).toEqual({
      body: { action: "want", items: [{ number: "ABC-001", category: "owned_cloud_only" }] },
    });
  });
});
