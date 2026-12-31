// (fork, Q512) 清除已完成: 确认框显示请求数, 只清点按钮时就有的那几个.
import { act, fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { TaskGroupPanel } from "@/components/task/task-group-panel";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const posts: unknown[] = [];
let groups = [1, 2];

beforeEach(async () => {
  posts.length = 0;
  groups = [1, 2];
  await i18n.changeLanguage("zh-CN");
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const request = input instanceof Request ? input : new Request(String(input), init);
      let body: unknown = { items: [], total: 0 };
      if (request.url.includes("/task-groups/clear/scope")) body = { group_ids: [...groups] };
      else if (request.method === "POST") {
        posts.push(JSON.parse(await request.text()));
        body = { cleared: 2, deleted_tasks: 2, skipped: 0 };
      }
      return new Response(JSON.stringify(body), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  vi.mocked(confirm).mockImplementation(async () => {
    groups.push(3); // 确认框开着时又来了一个请求
    return true;
  });
});

describe("清除已完成的请求", () => {
  it("确认框写请求数, 提交只带点按钮时的那几个", async () => {
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <TaskGroupPanel />
      </QueryClientProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: i18n.t("tasks:toolbar.clearDone") }));
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(vi.mocked(confirm).mock.calls[0]?.[0].message).toBe(
      i18n.t("tasks:groups.clearMessage", { count: 2 }),
    );
    expect(posts).toEqual([{ group_ids: [1, 2], include_failed: false }]);
  });
});
