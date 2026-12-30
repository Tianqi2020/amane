import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ActorIdentityPanel } from "@/components/media/actor-identity-panel";
import { renderAt } from "./route-harness";

const record = (site: string, status: string, source_url: string | null) => ({
  site,
  status,
  source_url,
  evidence: "none",
  common_films: 0,
  listed_films: 0,
  reason: "说明",
  detail: {},
  assessed_at: "2026-01-01T00:00:00Z",
});
const review = (field: string, candidates: Record<string, string[]>) => ({
  field,
  kind: field.startsWith("source:") ? "unverified" : "conflict",
  status: "pending",
  candidates,
  reason: "",
  updated_at: "2026-01-01T00:00:00Z",
});

function serve(identity: unknown, sites: string[] = []) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      const body = url.pathname.endsWith("/identity") ? identity : { sites };
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const show = () =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ActorIdentityPanel actorId={1} />
    </QueryClientProvider>,
  );
const hrefs = (site: string) =>
  screen.getAllByText(site).map((el) => el.closest("a")?.getAttribute("href") ?? null);

describe("ActorIdentityPanel: 站名可点开该站页面", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("没采用的站有网址时可点开, 没有网址时只显示站名", async () => {
    serve({
      records: [
        record("wikipedia", "unused", "https://example.com/wiki"),
        record("javdb", "held", null),
      ],
      reviews: [],
    });
    await show();
    await waitFor(() => expect(hrefs("wikipedia")).toEqual(["https://example.com/wiki"]));
    expect(hrefs("javdb")).toEqual([null]);
  });

  it("待审候选、整站待核对与已采信的站也给链接", async () => {
    serve(
      {
        records: [
          record("minnano", "accepted", "https://example.com/m"),
          record("wikidata", "held", "https://example.com/w"),
        ],
        reviews: [review("birthday", { "1990-01-01": ["minnano"] }), review("source:wikidata", {})],
      },
      ["minnano"],
    );
    await show();
    await waitFor(() =>
      expect(hrefs("minnano")).toEqual(["https://example.com/m", "https://example.com/m"]),
    );
    expect(hrefs("wikidata")).toEqual(["https://example.com/w", "https://example.com/w"]);
  });

  it("没有自动撤回的合并显示理由与候选, 不显示内部字段名", async () => {
    const field = "identity:unmerge:架空名";
    serve({
      records: [],
      reviews: [{ ...review(field, { 架空名: ["minnano"] }), reason: "合并依据不成立" }],
    });
    await show();
    await waitFor(() => expect(screen.getByText("合并依据不成立")).toBeTruthy());
    expect(screen.getByText("架空名")).toBeTruthy();
    expect(screen.queryByText(`${field}:`)).toBeNull();
  });
});
