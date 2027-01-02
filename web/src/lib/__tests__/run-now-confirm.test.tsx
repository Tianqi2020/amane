// (fork) Q466 G10c-25: 几个按钮一点就发. 后端动作 (读代码核过): 定时任务「立即执行」清理类会跑 CleanupHandler, 删缺文件的记录
// 与没人引用的资源文件, 不可撤销; 论坛「全部马上开始」「立即搜索」排论坛任务, 下载计入账号每日次数.
// 断言: 点下去先要确认, 没确认之前不发请求. (占位图裁决只记账本、不删文件, 这里不测.)
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ForumCard } from "@/components/forum/forum-card";
import { SchedulesPage } from "@/components/schedule/schedules-page";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

function fakeApi(reads: Record<string, unknown>) {
  const posts: string[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      if (request.method === "POST") posts.push(path);
      const body = request.method === "GET" ? reads[path] : undefined;
      if (body === undefined) return new Promise<Response>(() => {});
      return new Response(JSON.stringify(body), {
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch,
  });
  return posts;
}

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

const show = (ui: React.ReactNode) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      {ui}
      <ConfirmHost />
    </QueryClientProvider>,
  );

it("asks before running a cleanup schedule now", async () => {
  const posts = fakeApi({
    "/api/schedules": {
      items: [
        {
          id: 1,
          name: "清理",
          cron: "0 4 * * 1",
          cron_local: true,
          task_type: "cleanup",
          payload: { type: "cleanup" },
          enabled: true,
          last_run: null,
          next_run: null,
        },
      ],
    },
  });
  await show(<SchedulesPage />);
  fireEvent.click(await screen.findByRole("button", { name: i18n.t("schedules:actions.trigger") }));
  await settle();
  expect(posts).toEqual([]);
});

it("asks before a forum search that spends the daily quota", async () => {
  const posts = fakeApi({
    "/api/forum/status": {
      enabled: true,
      running: false,
      boards: [{ board_id: "1", name: "板", used: 0, daily_limit: 5, remaining: 5 }],
      boards_read_at: null,
      reset_at: null,
      last_run: null,
      tracking: { total: 1, active: 1, found: 0 },
      login: {
        state: "logged_in",
        last_login_at: null,
        window: { state: "idle" },
      },
    },
  });
  await show(<ForumCard />);
  const run = await screen.findByRole("button", { name: i18n.t("forum:card.run.button") });
  await screen.findByText(i18n.t("forum:card.quota.title"));
  await new Promise((resolve) => setTimeout(resolve, 50));
  fireEvent.click(run);
  await settle();
  expect(posts).toEqual([]);
});

it("(Q466 G10c-25) 论坛「立即搜索」: 取消不发请求, 确认后才发一次", async () => {
  const posts = fakeApi({
    "/api/forum/status": {
      enabled: true,
      running: false,
      boards: [{ board_id: "1", name: "板", used: 0, daily_limit: 5, remaining: 5 }],
      boards_read_at: null,
      reset_at: null,
      last_run: null,
      tracking: { total: 1, active: 1, found: 0 },
      login: {
        state: "logged_in",
        last_login_at: null,
        window: { state: "idle" },
      },
    },
  });
  await show(<ForumCard />);
  const run = await screen.findByRole("button", { name: i18n.t("forum:card.run.button") });
  await screen.findByText(i18n.t("forum:card.quota.title"));
  await new Promise((resolve) => setTimeout(resolve, 50));
  fireEvent.click(run);
  await settle();
  fireEvent.click(screen.getByRole("button", { name: i18n.t("common:actions.cancel") }));
  await settle();
  expect(posts).toEqual([]);
  fireEvent.click(run);
  await settle();
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: i18n.t("forum:card.run.button") }));
  await settle();
  expect(posts).toEqual(["/api/forum/run"]);
});
