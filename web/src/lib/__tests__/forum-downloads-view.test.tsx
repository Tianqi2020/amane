// (fork) 下载列表的「进行中 / 已结束」记住上次的选择 (R-58).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ForumDownloadsTab } from "@/components/forum/forum-downloads-tab";
import { renderAt } from "./route-harness";

// jsdom 没有 ResizeObserver, 分段控件要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const requests: string[] = [];

async function show() {
  requests.length = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      requests.push(new URL(input instanceof Request ? input.url : input).search);
      return new Response(
        JSON.stringify({ items: [], total: 0, forum: { enabled: true, login_state: "logged_in" } }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ForumDownloadsTab />
    </QueryClientProvider>,
  );
  await screen.findByText("forum:download.list.empty");
}

describe("下载列表的视图", () => {
  beforeEach(() => window.localStorage.clear());

  it("选「已结束」后离开再回来还是「已结束」", async () => {
    await show();
    expect(requests.at(-1)).toBe("");
    await act(async () => {
      screen.getByText("forum:download.list.view.ended").click();
    });
    cleanup();
    await show();
    expect(requests.at(0)).toContain("status=canceled");
  });
});
