import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DiffSection } from "@/components/javlibrary-sync/diff-section";
import { renderAt } from "./route-harness";

const state = vi.hoisted(() => ({
  readAt: null as string | null,
  sent: [] as unknown[],
  extra: {} as Record<string, number>,
}));

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  javlibraryDiffsOptions: () => ({
    queryKey: ["jl-diffs", state.readAt],
    queryFn: async () => ({
      cloud_read_at: state.readAt,
      total: state.readAt ? 1 : 0,
      pending_total: 0,
      sync_all: {
        owned_add: 3,
        watched_add: 2,
        wanted_add: 1,
        watched_remove: 4,
        wanted_remove: 5,
      },
      counts: { owned_cloud_only: state.readAt ? 1 : 0, ...state.extra },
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

async function show(readAt: string | null, extra: Record<string, number> = {}) {
  state.readAt = readAt;
  state.extra = extra;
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

  it("全部差异同步到账号: 确认后才提交", async () => {
    await show("2026-12-28T00:00:00Z", { watched_cloud_only: 4 });
    await screen.findByRole("checkbox", { name: /selectRow/ });
    fireEvent.click(screen.getByText("javlibrarySync.diffs.scope.all"));
    fireEvent.click(screen.getByRole("button", { name: "javlibrarySync.diffs.action.to_cloud" }));
    expect(await screen.findByText("javlibrarySync.diffs.confirmAll.add")).toBeTruthy();
    expect(screen.getByText("javlibrarySync.diffs.confirmAll.remove")).toBeTruthy();
    expect(state.sent).toHaveLength(0);
    fireEvent.click(
      screen.getByRole("button", { name: "javlibrarySync.diffs.confirmAll.confirm" }),
    );
    await waitFor(() => expect(state.sent).toHaveLength(1));
    expect(state.sent[0]).toEqual({ body: { action: "to_cloud", all: true } });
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
