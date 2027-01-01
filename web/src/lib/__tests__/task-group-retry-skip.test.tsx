// (fork, R-94) 请求分组里重试时后端跳过没记清单的 115 整理任务: 提示里写明.
import { notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { TaskGroupItem } from "@/client/types.gen";
import { GroupTasks } from "@/components/task/task-group-panel";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

vi.mock("@/components/task/task-tree", () => ({
  TaskTree: ({ actions }: { actions: { onRetry: (id: number) => void } }) => (
    <button type="button" onClick={() => actions.onRetry(1)}>
      retry-one
    </button>
  ),
}));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

describe("请求分组里重试", () => {
  it("跳过没记清单的 115 整理任务时提示里写明", async () => {
    await i18n.changeLanguage("zh-CN");
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string, init?: RequestInit) => {
        const request = input instanceof Request ? input : new Request(String(input), init);
        const body =
          request.method === "POST"
            ? { affected: 0, skipped: 1, skipped_unreviewed: 1 }
            : { items: [], total: 0 };
        return new Response(JSON.stringify(body), {
          headers: { "content-type": "application/json" },
        });
      }) as typeof fetch,
    });
    const show = vi.spyOn(notifications, "show");
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <GroupTasks group={{ id: 1 } as TaskGroupItem} />
      </QueryClientProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "retry-one" }));
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(show.mock.calls.at(-1)?.[0].message).toContain(
      i18n.t("tasks:batch.skippedUnreviewed", { count: 1 }),
    );
    show.mockRestore();
  });
});
