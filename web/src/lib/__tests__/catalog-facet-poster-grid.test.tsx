import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { FacetCoverResponse, FacetResponse } from "@/client/types.gen";
import { PageSizeSelect } from "@/components/common/page-size-select";
import { CatalogFacetPosterGrid } from "@/components/media/catalog-facet-poster-grid";
import { PAGE_SIZE_ALL } from "@/lib/page-size";
import { useUIStore } from "@/stores/ui";
import { renderAt } from "./route-harness";

const facet = (id: number, name: string, count: number): FacetResponse => ({
  id,
  name,
  count,
  is_favorite: false,
});

const cover = (facetId: number, url: string): FacetCoverResponse => ({
  facet_id: facetId,
  metadata_id: facetId * 10,
  number: `AAA-00${facetId}`,
  poster_url: url,
});

async function renderGrid(items: FacetResponse[], covers: FacetCoverResponse[] | null) {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <CatalogFacetPosterGrid kind="series" items={items} covers={covers} loading={false} />
    </QueryClientProvider>,
  );
}

describe("CatalogFacetPosterGrid: 分类海报模式", () => {
  it("按分类 id 配上各自的海报, 没有海报的分类画占位; 卡片链到分类详情", async () => {
    await renderGrid(
      [facet(1, "系列甲", 3), facet(2, "系列乙", 1)],
      [cover(1, "/api/resources/1.jpg")],
    );
    const first = screen.getByText("系列甲").closest("a");
    const second = screen.getByText("系列乙").closest("a");
    expect(first?.getAttribute("href")).toContain("/catalog/series/1");
    expect(first?.querySelector("img")?.getAttribute("src")).toBe("/api/resources/1.jpg");
    expect(second?.getAttribute("href")).toContain("/catalog/series/2");
    expect(second?.querySelector("img")).toBeNull();
  });

  it("covers 为空 (没带 with_cover) 时全画占位, 不报错", async () => {
    await renderGrid([facet(1, "系列甲", 3)], null);
    expect(screen.getByText("系列甲").closest("a")?.querySelector("img")).toBeNull();
  });

  it("没有分类时显示空状态", async () => {
    await renderGrid([], []);
    expect(screen.getByText("status.empty")).toBeTruthy();
  });
});

describe("PageSizeSelect: 「全部」显示成文字", () => {
  it.each([
    [PAGE_SIZE_ALL, "pagination.pageSizeAll"],
    [500, "pagination.pageSizeShort"],
  ] as const)("页大小 %s 显示 %s", async (size, label) => {
    useUIStore.getState().setPageSize("catalogList", size);
    await renderAt("/page", <PageSizeSelect sizeKey="catalogList" />);
    expect(screen.getByRole("button").textContent).toContain(label);
  });
});
