// (fork, Q403) 整组处理与一键确认只带用户看到的条目 id.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { act, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { CostarGroups } from "@/components/reviews/costar-reviews";
import { BatchConfirmButton } from "@/components/reviews/facet-dedup-reviews";
import { ReviewSuggestButtons } from "@/components/reviews/review-suggest-buttons";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

const posts: unknown[] = [];

function serve(listing: unknown, reply: unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      if (req.method === "POST") posts.push(JSON.parse(await req.text()));
      return new Response(JSON.stringify(req.method === "POST" ? reply : listing), {
        headers: { "content-type": "application/json", "x-undo-batch": "b1" },
      });
    }) as typeof fetch,
  });
}

beforeEach(() => {
  posts.length = 0;
  vi.mocked(confirm).mockResolvedValue(true);
});

async function show(ui: ReactNode) {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );
}

async function click(text: string) {
  const button = (await screen.findByText(text)).closest("button");
  await act(async () => {
    button?.click();
    await new Promise((r) => setTimeout(r, 30));
  });
}

describe("批量处理只带列出来的条目", () => {
  it("共演整组采纳带这一组的 record_id", async () => {
    const films = [
      { metadata_id: 1, number: "ABC-001", record_id: 11 },
      { metadata_id: 2, number: "ABC-002", record_id: 12 },
    ];
    serve(
      { items: [{ name: "甲", count: 2, reasons: [], groups: [], films }], total: 1 },
      { action: "adopt", records: 2, skipped: [] },
    );
    await show(<CostarGroups />);
    await click("costars.groups.adoptAll");
    expect(posts).toEqual([{ name: "甲", action: "adopt", record_ids: [11, 12] }]);
  });

  it("分类重名一键确认带清单里的 id", async () => {
    serve(
      {
        threshold: 0.8,
        total: 3,
        items: [
          { id: 5, names: ["甲", "甲 "], suggested_canonical: "甲" },
          { id: 6, names: ["乙", "乙 "], suggested_canonical: "乙" },
        ],
      },
      { merged: [5, 6], failed: {}, skipped: [], sync_task_ids: [] },
    );
    await show(<BatchConfirmButton />);
    await click("facetDedup.batch.button");
    expect(posts).toEqual([
      {
        items: [
          { id: 5, names: ["甲", "甲 "], suggested_canonical: "甲" },
          { id: 6, names: ["乙", "乙 "], suggested_canonical: "乙" },
        ],
      },
    ]);
  });

  it("建议批量确认只带清单里会执行的 id", async () => {
    serve(
      {
        threshold: 0.8,
        total: 1,
        items: [
          { ref_id: 7, choice: "adopt", applies: true },
          { ref_id: 8, choice: "same", applies: false },
        ],
      },
      { done: [7], failed: {}, skipped: [] },
    );
    await show(<ReviewSuggestButtons kind="costar" part="confirm" onChanged={() => {}} />);
    await click("reviewSuggest.button");
    expect(posts).toEqual([{ items: [{ ref_id: 7, choice: "adopt" }] }]);
  });

  // (fork, Q592) 三处批量处理的完成提示都带这一批的撤销 (应答头里的批次号)
  it.each([
    ["共演整组", <CostarGroups key="g" />, "costars.groups.adoptAll"],
    ["分类重名", <BatchConfirmButton key="f" />, "facetDedup.batch.button"],
    [
      "建议批量确认",
      <ReviewSuggestButtons key="s" kind="costar" part="confirm" onChanged={() => {}} />,
      "reviewSuggest.button",
    ],
  ])("%s完成后可整批撤销", async (_name, ui, button) => {
    const toast = vi.spyOn(notifications, "show");
    const films = [{ metadata_id: 1, number: "ABC-001", record_id: 11 }];
    serve(
      {
        threshold: 0.8,
        total: 2,
        items: [
          { name: "甲", count: 2, reasons: [], groups: [], films, id: 5, names: ["甲", "甲 "] },
          {
            ref_id: 7,
            choice: "adopt",
            applies: true,
            name: "乙",
            count: 1,
            films,
            reasons: [],
            groups: [],
            id: 6,
            names: ["乙"],
          },
        ],
      },
      { action: "adopt", records: 1, done: [7], merged: [5], failed: {}, skipped: [] },
    );
    await show(ui);
    await click(button);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ id: "undo-b1" }));
    toast.mockRestore();
  });
});
