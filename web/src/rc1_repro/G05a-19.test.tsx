// RC1 G05a-19: 「马上开始」遇到已有论坛任务时, 这几个番号并没有排进任务 (接口回 task_id: null, 只记一条 info),
// 页面却仍提示「已排队, 马上去论坛搜索」. 前提: 定时或手动的论坛任务正在排队 / 运行 (routes/downloads.py 的
// create_task_if_none_active 返回空). 断言: 这时给用户的提示不能和真的排上了一样.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { notifications } from "@mantine/notifications";
import { expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { useDownloadActions } from "@/components/downloads/use-download-actions";
import i18n from "@/i18n";
import { renderAt } from "../lib/__tests__/route-harness";

function Start() {
  const { start } = useDownloadActions();
  return (
    <button
      type="button"
      onClick={() => start.mutate({ body: { numbers: ["ABC-001"], mode: "now" } })}
    >
      go
    </button>
  );
}

it("says the numbers are waiting when no forum task was queued for them", async () => {
  const show = vi.spyOn(notifications, "show");
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const path = new URL(input instanceof Request ? input.url : input).pathname;
      if (path !== "/api/downloads/start") return new Promise<Response>(() => {});
      return new Response(
        JSON.stringify({ results: [{ number: "ABC-001", result: "scheduled" }], task_id: null }),
        { status: 202, headers: { "content-type": "application/json" } },
      );
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <Start />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "go" }));
  await waitFor(() => expect(show).toHaveBeenCalled());
  expect(show.mock.calls[0][0].message).not.toBe(i18n.t("forum:download.toast.startedNow"));
});
