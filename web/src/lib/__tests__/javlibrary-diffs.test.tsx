import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DiffSection } from "@/components/javlibrary-sync/diff-section";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

const state = vi.hoisted(() => ({
  readAt: null as string | null,
  sent: [] as unknown[],
  extra: {} as Record<string, number>,
  skipped: false,
  clearable: 0,
}));

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  javlibraryDiffsOptions: () => ({
    queryKey: ["jl-diffs", state.readAt],
    queryFn: async () => ({
      cloud_read_at: state.readAt,
      total: state.readAt ? 1 : 0,
      pending_total: 0,
      pending_writes: 0,
      actionable: {
        owned_cloud_only: state.readAt ? 1 : 0,
        ...state.extra,
      },
      clearable_watched: state.clearable,
      sync_all: {
        owned_add: 3,
        watched_add: 2,
        wanted_add: 1,
        watched_remove: 4,
        wanted_remove: 5,
      },
      snapshots: { all: "v-all" },
      counts: { owned_cloud_only: state.readAt ? 1 : 0, ...state.extra },
      items: state.readAt
        ? [
            {
              number: "ABC-001",
              category: "owned_cloud_only",
              local: { owned: false, watched: false, wanted: false },
              cloud: { owned: true, watched: false, wanted: false },
              notes: [],
              skipped: state.skipped,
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

async function show(readAt: string | null, extra: Record<string, number> = {}, clearable = 0) {
  state.readAt = readAt;
  state.extra = extra;
  state.skipped = false;
  state.sent = [];
  state.clearable = clearable;
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <DiffSection />
      <ConfirmHost />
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

const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const confirmSubmit = async () =>
  fireEvent.click(
    await screen.findByRole("button", { name: "javlibrarySync.diffs.confirm.submit" }),
  );

afterEach(cleanup);

describe("JavLibrary 差异", () => {
  it("没读过账号时说明还没读过", async () => {
    await show(null);
    expect(await screen.findByText("javlibrarySync.neverRead")).toBeTruthy();
  });

  it("全部差异同步到账号: 确认后才提交", async () => {
    await show("2026-12-28T00:00:00Z", { watched_cloud_only: 4 });
    await screen.findByRole("checkbox", { name: /selectRow/ });
    fireEvent.click(screen.getByText("javlibrarySync.diffs.scope.all"));
    click("javlibrarySync.diffs.action.to_cloud");
    expect(await screen.findByText("javlibrarySync.diffs.confirm.accountAdd")).toBeTruthy();
    expect(screen.getByText("javlibrarySync.diffs.confirm.accountRemove")).toBeTruthy();
    expect(state.sent).toHaveLength(0);
    await confirmSubmit();
    await waitFor(() => expect(state.sent).toHaveLength(1));
    expect(state.sent[0]).toEqual({ body: { action: "to_cloud", all: true, seen: "v-all" } });
  });

  it("全部账号同步到本地: 按类别列条数, 确认后才提交", async () => {
    await show("2026-12-28T00:00:00Z", { watched_cloud_only: 4, wanted_local_only: 2 });
    await screen.findByRole("checkbox", { name: /selectRow/ });
    fireEvent.click(screen.getByText("javlibrarySync.diffs.scope.all"));
    click("javlibrarySync.diffs.action.to_local");
    expect(await screen.findByText("javlibrarySync.diffs.confirm.cancelRequests")).toBeTruthy();
    expect(screen.getByText("javlibrarySync.diffs.confirm.markWatched")).toBeTruthy();
    expect(screen.queryByText("javlibrarySync.diffs.confirm.addRequests")).toBeNull();
    expect(state.sent).toHaveLength(0);
    await confirmSubmit();
    await waitFor(() => expect(state.sent).toHaveLength(1));
    expect(state.sent[0]).toEqual({ body: { action: "to_local", all: true, seen: "v-all" } });
  });

  it("清掉本地「看过」的条数只算清得掉的, 一条都清不掉时不出这一行", async () => {
    const toLocal = async (clearable: number) => {
      const counts = { watched_local_only: 3, watched_cloud_only: 1 };
      await show("2026-12-28T00:00:00Z", counts, clearable);
      await screen.findByRole("checkbox", { name: /selectRow/ });
      fireEvent.click(screen.getByText("javlibrarySync.diffs.scope.all"));
      click("javlibrarySync.diffs.action.to_local");
      await screen.findByText("javlibrarySync.diffs.confirm.markWatched");
      return screen.queryByText("javlibrarySync.diffs.confirm.unmarkWatched");
    };
    expect(await toLocal(1)).toBeTruthy();
    cleanup();
    expect(await toLocal(0)).toBeNull();
  });

  it("账号拥有而本地没有的, 选中后三选一: 没有默认项, 确认后才提交", async () => {
    await show("2026-12-28T00:00:00Z");
    fireEvent.click(await screen.findByRole("checkbox", { name: /selectRow/ }));
    expect(
      screen.getByRole("button", { name: "javlibrarySync.diffs.action.to_cloud" }),
    ).toHaveProperty("disabled", true);
    click("javlibrarySync.diffs.action.choose");
    const submit = await screen.findByRole("button", {
      name: "javlibrarySync.diffs.choose.confirm",
    });
    expect(submit).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByRole("radio", { name: "javlibrarySync.diffs.choose.want" }));
    fireEvent.click(submit);
    expect(await screen.findByText("javlibrarySync.diffs.confirm.wantOwned")).toBeTruthy();
    expect(state.sent).toHaveLength(0);
    await confirmSubmit();
    await waitFor(() => expect(state.sent).toHaveLength(1));
    expect(state.sent[0]).toEqual({
      body: { action: "want", items: [{ number: "ABC-001", category: "owned_cloud_only" }] },
    });
  });

  it("忽略过的行不给勾选框, 旁边说明", async () => {
    await show("2026-12-28T00:00:00Z");
    cleanup();
    state.skipped = true;
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <DiffSection />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("javlibrarySync.diffs.skippedHint")).toBeTruthy();
    expect(screen.queryByRole("checkbox", { name: /selectRow/ })).toBeNull();
  });
});
