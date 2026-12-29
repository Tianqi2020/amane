// (fork) 系列部数「N/X」、系列封面 2x2 与系列补全看图的作品组.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getConfigQueryKey } from "@/client/@tanstack/react-query.gen";
import type { FacetCoverResponse, FacetResponse } from "@/client/types.gen";
import { CatalogFacetPosterGrid } from "@/components/media/catalog-facet-poster-grid";
import { FanartLightbox } from "@/components/media/fanart-lightbox";
import { countRatio } from "@/lib/series-count";
import { renderAt } from "./route-harness";

afterEach(cleanup);

it.each([
  [25, 20, 30, "20/30"],
  [25, 0, 30, "0/30"],
  [25, null, null, "25"],
  [25, undefined, undefined, "25"],
  [25, 0, 0, "25"],
])("本库 %i, 拥有 %s, 总数 %s → %s", (count, owned, total, expected) => {
  expect(countRatio(count, owned, total)).toBe(expected);
});

describe("系列海报: 2x2", () => {
  const facet: FacetResponse = {
    id: 1,
    name: "系列甲",
    count: 5,
    is_favorite: false,
    series_total: 8,
    series_owned: 3,
  };
  const cover = (mosaic: string[]): FacetCoverResponse => ({
    facet_id: 1,
    metadata_id: 10,
    number: "AAA-001",
    poster_url: "/api/resources/1.jpg",
    mosaic_urls: mosaic,
  });
  const four = [1, 2, 3, 4].map((n) => `/api/resources/${n}.jpg`);

  async function renderGrid(mosaicOn: boolean, urls: string[], kind: "series" | "studio") {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
    client.setQueryData(getConfigQueryKey(), {
      series_shelf: { mosaic_cover: mosaicOn },
    } as never);
    await renderAt(
      "/page",
      <QueryClientProvider client={client}>
        <CatalogFacetPosterGrid
          kind={kind}
          items={[facet]}
          covers={[cover(urls)]}
          loading={false}
        />
      </QueryClientProvider>,
    );
    return screen.getByText("系列甲").closest("a");
  }

  it.each([
    ["开着且有 4 张", true, four, "series", 4],
    ["关着", false, four, "series", 1],
    ["不足 4 部", true, [], "series", 1],
    ["别的分类", true, four, "studio", 1],
  ] as const)("%s", async (_name, on, urls, kind, images) => {
    const card = await renderGrid(on, [...urls], kind);
    expect(card?.querySelectorAll("img")).toHaveLength(images);
    expect(card?.querySelector("[data-testid='cover-mosaic']") != null).toBe(images === 4);
  });

  it("徽标写 N/X", async () => {
    await renderGrid(true, four, "series");
    expect(screen.getByText(/browse\.countOfTotal/)).toBeTruthy();
  });
});

describe("看图: 作品组", () => {
  const items = [
    { number: "A-1", images: ["/a1.jpg", "/a1b.jpg"] },
    { number: "A-2", images: ["/a2.jpg", "/a2b.jpg", "/a2c.jpg"] },
    { number: "A-3", images: ["/a3.jpg"] },
  ];
  const open = (initialNumber = "A-1") =>
    render(<FanartLightbox works={{ items, initialNumber }} onClose={vi.fn()} />, {
      wrapper: MantineProvider,
    });
  const src = () => screen.getByRole("img").getAttribute("src");
  // 换图后地址经加载队列在下一个微任务给出.
  const press = (name: string) =>
    act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });
  const key = (name: string) =>
    act(async () => {
      fireEvent.keyDown(document.documentElement, { key: name, code: name });
    });

  it("两对按钮分别翻图与换作品, 换作品从封面看起, 首尾循环", async () => {
    open();
    await press("lightbox.nextStill");
    expect(src()).toBe("/a1b.jpg");
    await press("lightbox.nextStill");
    expect(src()).toBe("/a1.jpg");
    await press("lightbox.nextStill");
    await press("lightbox.nextWork");
    expect(src()).toBe("/a2.jpg");
    expect(screen.getByText("A-2")).toBeTruthy();
    await press("lightbox.prevStill");
    expect(src()).toBe("/a2c.jpg");
    await press("lightbox.prevWork");
    expect(src()).toBe("/a1.jpg");
    await press("lightbox.prevWork");
    expect(src()).toBe("/a3.jpg");
    // 只有一张图时不出翻图按钮
    expect(screen.queryByRole("button", { name: "lightbox.nextStill" })).toBeNull();
  });

  it.each([
    ["ArrowRight", "/a2b.jpg"],
    ["ArrowLeft", "/a2c.jpg"],
    ["ArrowDown", "/a3.jpg"],
    ["PageDown", "/a3.jpg"],
    ["ArrowUp", "/a1.jpg"],
    ["PageUp", "/a1.jpg"],
  ])("键盘 %s → %s", async (name, expected) => {
    open("A-2");
    await key(name);
    expect(src()).toBe(expected);
  });

  it("不传作品组时只有原来的一对按钮", async () => {
    render(<FanartLightbox images={["/a.jpg", "/b.jpg"]} onClose={vi.fn()} />, {
      wrapper: MantineProvider,
    });
    expect(screen.getByRole("button", { name: "actions.next" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "lightbox.nextWork" })).toBeNull();
    await act(async () => {
      fireEvent.keyDown(document.documentElement, { key: "ArrowDown", code: "ArrowDown" });
    });
    expect(src()).toBe("/b.jpg");
  });
});
