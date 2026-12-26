// (fork) 任务详情: 取消的任务不按失败显示; 中途失败的重审任务有日志就能整批撤销.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { TaskListItem } from "@/client/types.gen";
import { TaskDetailPanel } from "@/components/task/task-detail-panel";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

function serve(logs: number, task: object = {}) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      const path = new URL(req.url).pathname;
      const body = path.endsWith("/rejudge-log")
        ? { total: logs, items: [] }
        : path.endsWith("/logs")
          ? { entries: [] }
          : { id: 7, type: "review_rejudge", status: "failed", payload: {}, result: null, ...task };
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const actions = { onCancel: () => {}, onRetry: () => {}, onDelete: () => {}, pending: false };

const show = (task: TaskListItem) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <TaskDetailPanel task={task} linkKey={null} actions={actions} />
    </QueryClientProvider>,
  );

const undoLabel = () => i18n.t("nfoReviews:rejudge.undoTask.button", { num: 3 });

describe("TaskDetailPanel: 失败与取消", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("中途失败的重审任务有日志时给整批撤销", async () => {
    serve(3);
    await show({ id: 7, type: "review_rejudge", status: "failed", error: "boom" });
    await waitFor(() => expect(screen.getByText(undoLabel())).toBeTruthy());
    expect(screen.getByText(i18n.t("tasks:result.headline"))).toBeTruthy();
  });

  it("续做时预估过期的任务: 写明已处理几条, 按日志给整批撤销", async () => {
    const result = { type: "review_rejudge", stale: true, task_id: 7, applied: { withdraw: 3 } };
    serve(3, { status: "done", result });
    await show({ id: 7, type: "review_rejudge", status: "done" });
    await waitFor(() => expect(screen.getByText(undoLabel())).toBeTruthy());
    const badge = i18n.t("tasks:result.reviewRejudge.staleWritten", { value: 3 });
    expect(screen.getByText(badge)).toBeTruthy();
  });

  it("取消的任务不显示失败原因框; 没有日志没有撤销按钮", async () => {
    serve(0);
    await show({
      id: 7,
      type: "review_rejudge",
      status: "failed",
      cancelled: true,
      error: "cancelled by user",
    });
    await waitFor(() => expect(screen.getByText("cancelled by user")).toBeTruthy());
    expect(screen.queryByText(i18n.t("tasks:result.headline"))).toBeNull();
    expect(screen.queryByText(undoLabel())).toBeNull();
  });
});
