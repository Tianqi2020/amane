// (fork) Q441: 「重新开始」和分组视图里删任务记录先确认, 取消就不发请求.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { ResumeBanner } from "@/components/task/resume-banner";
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

const posted: unknown[] = [];

function serve(route: (path: string) => unknown) {
  posted.length = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const req = input instanceof Request ? input : new Request(input);
      const path = new URL(req.url).pathname;
      if (req.method === "POST") posted.push(await req.json());
      return new Response(JSON.stringify(route(path)), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
}

const show = (node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);

const click = (el: HTMLElement) => act(async () => el.click());

beforeEach(async () => {
  vi.mocked(confirm).mockClear();
  await i18n.changeLanguage("zh-CN");
});

describe("恢复横幅: 重新开始", () => {
  it.each([
    { ok: false, sent: [] },
    { ok: true, sent: [{ action: "restart" }] },
  ])("先确认 ($ok)", async ({ ok, sent }) => {
    vi.mocked(confirm).mockResolvedValue(ok);
    serve(() => ({ pending: true, scrape: 3, organize: 1, actor_scrape: 0, refresh: 0 }));
    await show(<ResumeBanner />);
    await click(await screen.findByRole("button", { name: i18n.t("tasks:resume.restart") }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    const message = String(vi.mocked(confirm).mock.lastCall?.[0].message);
    expect(message).toContain("字段审核");
    expect(message).toContain("解开");
    expect(message).toContain("整理任务重新提交");
    await waitFor(() => expect(posted).toEqual(sent));
  });
});

describe("按请求视图: 删任务记录", () => {
  it.each([
    { ok: false, sent: [] },
    { ok: true, sent: [{ action: "delete", task_ids: [11] }] },
  ])("先确认 ($ok)", async ({ ok, sent }) => {
    vi.mocked(confirm).mockResolvedValue(ok);
    const group = {
      id: 3,
      kind: "scan",
      status: "finished",
      title: "g",
      params: {},
      counts: {},
      phases: {},
    };
    serve((path) =>
      path.endsWith("/tasks")
        ? { items: [{ id: 11, type: "scrape", status: "done" }], total: 1 }
        : { items: [group], total: 1 },
    );
    await show(<TaskGroupPanel />);
    const expand = await waitFor(() => {
      const found = document.querySelector<HTMLButtonElement>("button[aria-expanded]");
      if (found == null) throw new Error("分组行还没出来");
      return found;
    });
    await click(expand);
    await click(await screen.findByRole("button", { name: i18n.t("common:actions.delete") }));
    await waitFor(() =>
      expect(confirm).toHaveBeenCalledWith(
        expect.objectContaining({ message: i18n.t("tasks:confirm.deleteMessage") }),
      ),
    );
    await waitFor(() => expect(posted).toEqual(sent));
  });
});
