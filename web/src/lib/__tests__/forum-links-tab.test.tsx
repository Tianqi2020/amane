import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ForumLinksTab } from "@/components/forum/forum-links-tab";
import { renderAt } from "./route-harness";

// jsdom 没有元素滚动, 分页工具栏换页时要用.
Element.prototype.scrollTo = () => {};

const item = {
  id: 1,
  source: "ed2k_115_archive",
  value: "ed2k://|file|x.part1.rar|1|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/",
  resource_id: "r1",
  quality: "unknown",
  also_in: [{ resource_id: "r2", board_name: "板二", title: "帖二" }],
  volume: { index: 2, total: 2, missing: [1] },
};

async function renderLinks(links: object[]) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(
        JSON.stringify({
          items: [{ number: "ABC-001", links }],
          total: 1,
          link_total: links.length,
          priority: [],
          post_order: "quality_first",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ForumLinksTab />
    </QueryClientProvider>,
  );
}

describe("ForumLinksTab: 合并条目与分卷", () => {
  it("分卷标记、也见于的板块名、按合并后的条数计数", async () => {
    await renderLinks([item]);
    expect(await screen.findByText("links.volume")).toBeTruthy();
    expect(screen.getByText("links.volumeMissing")).toBeTruthy();
    expect(screen.getByText("links.alsoIn")).toBeTruthy();
    const post = screen.getByText("板二").closest("a");
    expect(post?.getAttribute("href")).toBe("/api/forum/resources/r2/open");
  });

  it("看不出文件名的链接: 推出的分卷与同帖条数各有标记", async () => {
    const plain = { ...item, source: "fichier", also_in: [] };
    await renderLinks([
      {
        ...plain,
        value: "https://1fichier.com/?a",
        volume: { index: 1, total: 2, missing: [], guessed: true },
      },
      { ...plain, id: 2, value: "https://1fichier.com/?b", volume: null, together: 3 },
    ]);
    expect(await screen.findByText("links.volumeGuessed")).toBeTruthy();
    expect(screen.getByText("links.together")).toBeTruthy();
    expect(screen.queryByText("links.volume")).toBeNull();
  });
});
