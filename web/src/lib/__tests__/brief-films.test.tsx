import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { FacetNameBrief } from "@/client/types.gen";
import { BriefFilms } from "@/components/reviews/facet-name-sources";
import { renderAt } from "./route-harness";

const brief = (films: FacetNameBrief["films"], total: number): FacetNameBrief => ({
  script: "ja",
  script_basis: "",
  total,
  sources: {},
  inferred_sources: {},
  films,
});

describe("BriefFilms: 分类重名每个写法直接列出影片", () => {
  it("列番号、带来处链到影片详情, 并写共几部", async () => {
    await renderAt(
      "/page?tab=facetDedup&page=2",
      <BriefFilms
        brief={brief(
          [
            { id: 7, number: "ABC-001", sources: [], exact: true },
            { id: 8, number: "ABC-002", sources: [], exact: true },
          ],
          30,
        )}
      />,
    );
    const link = screen.getByText("ABC-001").closest("a");
    expect(link?.getAttribute("href")).toContain("/meta/7");
    expect(decodeURIComponent(link?.getAttribute("href") ?? "")).toContain(
      "from=/page?tab=facetDedup&page=2",
    );
    expect(screen.getByTestId("facet-brief-films").textContent).toContain(
      "facetDedup.sources.total",
    );
  });

  it("没有影片时不渲染", async () => {
    await renderAt("/page", <BriefFilms brief={brief([], 0)} />);
    expect(screen.queryByTestId("facet-brief-films")).toBeNull();
  });
});
