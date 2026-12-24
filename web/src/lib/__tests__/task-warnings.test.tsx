import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { TaskWarnings } from "@/components/task/task-warnings";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const WARNINGS = [{ step: "部分没做成", subject: "1 项", reason: "连不上" }];

function serve(): string[] {
  const posted: string[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      posted.push(`${req.method} ${new URL(req.url).pathname}`);
      return new Response("{}", { status: 202, headers: { "content-type": "application/json" } });
    }) as typeof fetch,
  });
  return posted;
}

const show = (detail: object) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <TaskWarnings detail={detail} />
    </QueryClientProvider>,
  );

describe("TaskWarnings: 重做失败项", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("可重做时点按钮只发一次重做请求", async () => {
    const posted = serve();
    await show({ id: 7, redo_available: true, warnings: WARNINGS });
    await act(async () => {
      screen.getByText(i18n.t("tasks:warnings.redoFailed")).closest("button")?.click();
    });
    await waitFor(() => expect(posted).toEqual(["POST /api/tasks/7/redo-failed"]));
  });

  it("没有可重做的或已经重做过就没有按钮", async () => {
    await show({ id: 7, redo_available: true, retried_by: 9, warnings: WARNINGS });
    expect(screen.queryByText(i18n.t("tasks:warnings.redoFailed"))).toBeNull();
  });
});
