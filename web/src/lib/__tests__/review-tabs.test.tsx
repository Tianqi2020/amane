// (fork) 待处理各分页: 加载 / 出错 / 空列表分得清, 落盘前确认的重审收在「更多」里.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { PlaceholderReviewCard } from "@/components/data-usage/placeholder-review-card";
import { UnresolvedReviews } from "@/components/reviews/unresolved-reviews";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

function serve(body: unknown, status = 200) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      })) as typeof fetch,
  });
}

const show = (node: React.ReactNode) =>
  renderAt(
    "/page",
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {node}
    </QueryClientProvider>,
  );

beforeEach(() => {
  // jsdom 没有 ResizeObserver, 分段控件要用.
  window.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  document.body.innerHTML = "";
});

describe("待处理分页的三态", () => {
  const empty = () => screen.queryByText(i18n.t("dataUsage:placeholders.empty"));

  it("读取失败给重试, 不写「没有待审」", async () => {
    serve({ detail: "boom" }, 500);
    await show(<PlaceholderReviewCard />);
    await screen.findByRole("button", { name: i18n.t("common:actions.retry") });
    expect(empty()).toBeNull();
    serve({ suspects: [] });
    fireEvent.click(screen.getByRole("button", { name: i18n.t("common:actions.retry") }));
    await waitFor(() => expect(empty()).not.toBeNull());
    expect(screen.getByText(i18n.t("nfoReviews:totalCount", { num: 0 }))).toBeTruthy();
  });
});

describe("落盘前确认的工具栏", () => {
  it("重审默认收起, 点「更多」才出现", async () => {
    serve({
      films: [],
      total: 0,
      items: [],
      summary: {
        ready_films: 0,
        blocked_films: 0,
        released_films: 0,
        gate_kinds: [],
        by_kind: {},
      },
    });
    await show(<UnresolvedReviews />);
    const rejudge = () =>
      screen.queryByRole("button", { name: i18n.t("nfoReviews:rejudge.buttonActorField") });
    const more = await screen.findByRole("button", {
      name: i18n.t("nfoReviews:unresolved.more"),
    });
    expect(rejudge()).toBeNull();
    fireEvent.click(more);
    expect(rejudge()).not.toBeNull();
  });
});
