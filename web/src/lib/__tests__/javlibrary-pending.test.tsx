import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PendingSection } from "@/components/javlibrary-sync/pending-section";
import { renderAt } from "./route-harness";

const sent = vi.hoisted(() => [] as unknown[]);

const item = (id: number, category: string) => ({
  id,
  number: "ABC-001",
  category,
  action: "to_cloud",
  write: "owned:add",
});

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  decisionHistoryOptions: () => ({
    queryKey: ["jl-pending"],
    queryFn: async () => ({
      groups: [
        {
          key: "ABC-001",
          items: [item(1, "owned_local_only"), item(2, "wanted_cloud_owned")],
        },
      ],
      total: 1,
      pending_total: 2,
    }),
  }),
  deleteDecisionHistoryMutation: () => ({
    mutationFn: async (variables: unknown) => {
      sent.push(variables);
      return { removed: 2 };
    },
  }),
}));

describe("JavLibrary 待执行", () => {
  it("同一种写入的几条合成一行, 取消时一起取消", async () => {
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <PendingSection total={2} onChanged={() => {}} />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "javlibrarySync.pending.show" }));
    const buttons = await screen.findAllByRole("button", {
      name: "javlibrarySync.pending.cancelOne",
    });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]!);
    await waitFor(() => expect(sent).toEqual([{ body: { ids: [1, 2] } }]));
  });
});
