// (fork, Q446 G10b-02) 分类重名一键确认的确认框写明合并后会改写 NFO.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { BatchConfirmButton } from "@/components/reviews/facet-dedup-reviews";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => false) }));

function serve(kind: string, syncNfo: boolean) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(new Request(input, init).url).pathname;
      const body =
        path === "/api/config"
          ? { facet_dedup: { sync_nfo: syncNfo } }
          : {
              threshold: 0.9,
              total: 1,
              items: [{ id: 1, kind, names: ["甲", "甲 "], suggested_canonical: "甲" }],
            };
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

beforeEach(() => vi.mocked(confirm).mockClear());

async function message(kind: string, syncNfo: boolean): Promise<string> {
  serve(kind, syncNfo);
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <BatchConfirmButton />
    </QueryClientProvider>,
  );
  const button = (await screen.findByText("facetDedup.batch.button")).closest("button");
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 30));
    button?.click();
  });
  await waitFor(() => expect(confirm).toHaveBeenCalled());
  return String(vi.mocked(confirm).mock.calls[0]?.[0].message);
}

describe("一键确认的确认框", () => {
  it("开着同步 NFO 时写明会改写 NFO", async () => {
    expect(await message("tag", true)).toContain("facetDedup.syncNote");
  });

  it.each([
    ["同步关着", "tag", false],
    ["导演不在 NFO 同步范围", "director", true],
  ])("%s 时不写", async (_name, kind, syncNfo) => {
    expect(await message(kind, syncNfo)).not.toContain("facetDedup.syncNote");
  });
});
