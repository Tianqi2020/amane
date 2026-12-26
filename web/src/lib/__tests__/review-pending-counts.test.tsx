// (fork) 待处理页签的待审数量, 与系列文件夹空列表的说明.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import {
  listDuplicateReviewsQueryKey,
  listIdentityReviewsQueryKey,
  listNfoReviewsQueryKey,
  listSeriesFolderReviewsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { useDuplicatePendingCount } from "@/components/reviews/duplicate-reviews";
import { useIdentityPendingCount } from "@/components/reviews/identity-reviews";
import {
  SeriesFolderReviews,
  useSeriesFolderPendingCount,
} from "@/components/reviews/series-folder-reviews";
import { useNfoPendingCount } from "@/components/reviews/use-nfo-pending-count";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

beforeEach(() => {
  // jsdom 没有 ResizeObserver, 分段控件要用.
  window.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

function serve(total: () => number, seen: URL[] = []) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      seen.push(new URL(input instanceof Request ? input.url : input));
      return new Response(JSON.stringify({ items: [], total: total() }), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

function Counts() {
  const values = [
    useIdentityPendingCount(),
    useDuplicatePendingCount(),
    useSeriesFolderPendingCount(),
    useNfoPendingCount(),
  ];
  return <span>{values.join(",")}</span>;
}

const show = (client: QueryClient, node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={client}>{node}</QueryClientProvider>);

describe("待审数量", () => {
  it("只取待审的总数, 列表失效后跟着刷新", async () => {
    let total = 7;
    const seen: URL[] = [];
    serve(() => total, seen);
    const client = new QueryClient();
    await show(client, <Counts />);
    await screen.findByText("7,7,7,7");
    expect(seen).toHaveLength(4);
    for (const url of seen) {
      expect(url.searchParams.get("status")).toBe("pending");
      expect(url.searchParams.get("limit")).toBe("1");
    }

    total = 3;
    await act(async () => {
      for (const queryKey of [
        listIdentityReviewsQueryKey(),
        listDuplicateReviewsQueryKey(),
        listSeriesFolderReviewsQueryKey(),
        listNfoReviewsQueryKey(),
      ]) {
        await client.invalidateQueries({ queryKey });
      }
    });
    await screen.findByText("3,3,3,3");
  });
});

describe("系列文件夹的空列表", () => {
  it("待审没有记录时说明原因, 并给去落盘前确认的链接", async () => {
    serve(() => 0);
    await show(new QueryClient(), <SeriesFolderReviews />);
    await screen.findByText(i18n.t("nfoReviews:series.onlyBlocked"));
    const link = screen.getByText(i18n.t("nfoReviews:series.toUnresolved")).closest("a");
    expect(link?.getAttribute("href")).toContain("tab=unresolved");
  });
});
