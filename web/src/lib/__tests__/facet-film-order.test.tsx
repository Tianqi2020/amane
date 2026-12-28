import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FacetDetailView } from "@/components/media/facet-detail-view";
import { renderAt } from "./route-harness";

const queries = vi.hoisted(() => [] as Record<string, unknown>[]);

vi.mock("@/client/@tanstack/react-query.gen", async (original) => ({
  ...(await original<object>()),
  getFacetOptions: () => ({
    queryKey: ["facet"],
    queryFn: async () => ({ id: 7, name: "系列甲", count: 0, is_favorite: false }),
  }),
  listMetadataInfiniteOptions: (options: { query: Record<string, unknown> }) => {
    queries.push(options.query);
    return { queryKey: ["films", options.query], queryFn: async () => ({ items: [], total: 0 }) };
  },
}));
vi.mock("@/components/series/series-works-section", () => ({ SeriesWorksSection: () => null }));

async function show(kind: string) {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <FacetDetailView kind={kind} facetId="7" />
    </QueryClientProvider>,
  );
  return queries.at(-1);
}

describe("分类详情页的影片网格顺序", () => {
  beforeEach(() => {
    queries.length = 0;
  });

  it("系列页按发行日排", async () => {
    expect(await show("series")).toEqual({ limit: 30, series_id: 7, sort_by: "release" });
  });

  it.each(["tag", "studio", "publisher"])("%s 页沿用接口默认顺序", async (kind) => {
    expect(await show(kind)).not.toHaveProperty("sort_by");
  });
});
