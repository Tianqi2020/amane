import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { HistoryModal } from "@/components/javlibrary-sync/history-modal";
import { renderAt } from "./route-harness";

const item = (id: number, error: string | null) => ({
  id,
  number: `ABC-00${id}`,
  category: "owned_local_only",
  action: "to_cloud",
  status: "done",
  error,
});

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  decisionHistoryOptions: () => ({
    queryKey: ["jl-history"],
    queryFn: async () => ({
      groups: [{ key: "1", items: [item(1, "cancel_too_late"), item(2, null)] }],
      total: 1,
      pending_total: 0,
    }),
  }),
}));

vi.stubGlobal(
  "ResizeObserver",
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
);

describe("JavLibrary 决定历史", () => {
  it("取消没赶上、已经写成的那条, 徽标醒目并写明原因", async () => {
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <HistoryModal opened onClose={() => {}} onChanged={() => {}} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("javlibrarySync.history.error.cancel_too_late")).toBeTruthy();
    const [late, normal] = screen
      .getAllByText("javlibrarySync.history.status.done")
      .map((label) => label.closest<HTMLElement>(".mantine-Badge-root")!);
    expect(late!.getAttribute("data-variant")).toBe("filled");
    expect(normal!.getAttribute("data-variant")).toBe("light");
  });
});
