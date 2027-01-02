// (fork) Q439: 确认框写的要和实际做的一致 (撤销弃置的番号清单、清除请求时「含失败」).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { BatchDiscardActions } from "@/components/metadata/batch-discard";
import { TaskGroupPanel } from "@/components/task/task-group-panel";
import i18n from "@/i18n";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => false) }));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });

function serve(route: (path: string) => unknown) {
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      return json(route(url.pathname));
    }) as typeof fetch,
  });
}

const show = (node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);

/** 最近一次确认框的正文. */
const lastMessage = () => String(vi.mocked(confirm).mock.lastCall?.[0].message);

const click = (el: HTMLElement) => act(async () => el.click());

beforeEach(async () => {
  vi.mocked(confirm).mockClear();
  await i18n.changeLanguage("zh-CN");
});

describe("批量撤销弃置的确认框: 只清状态的番号", () => {
  it.each([
    { count: 3, last: "ABC-003", rest: 0 },
    { count: 25, last: "ABC-020", rest: 5 },
  ])("$count 部: 番号不多拼数字, 超出上限写「另 N 部」", async ({ count, last, rest }) => {
    const items = Array.from({ length: count }, (_, i) => ({
      id: i + 1,
      number: `ABC-${String(i + 1).padStart(3, "0")}`,
      title: null,
      file_count: 1,
      discarded_at: "2026-12-01T00:00:00Z",
    }));
    serve(() => ({
      submitted: 0,
      skipped: [],
      restore_count: 0,
      clear_only_count: count,
      restore_ids: [],
      clear_only_ids: items.map((item) => item.id),
    }));
    await show(<BatchDiscardActions items={items} />);
    await click(
      screen.getByRole("button", { name: i18n.t("metadata:batchDiscard.restoreAction") }),
    );
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    const tail = rest > 0 ? i18n.t("metadata:batchDiscard.clearListMore", { count: rest }) : "";
    expect(lastMessage().endsWith(`${last}${tail}`)).toBe(true);
    if (rest > 0) expect(tail).toContain(String(rest));
  });
});

describe("清除请求的确认框: 含失败", () => {
  it.each([
    { includeFailed: false, key: "tasks:groups.clearMessage" },
    { includeFailed: true, key: "tasks:groups.clearMessageIncludeFailed" },
  ] as const)("含失败=$includeFailed", async ({ includeFailed, key }) => {
    serve(() => ({ items: [], total: 0, group_ids: [1, 2] }));
    await show(<TaskGroupPanel />);
    if (includeFailed) {
      await click(screen.getByLabelText(i18n.t("tasks:groups.clearIncludeFailed")));
    }
    await click(screen.getByRole("button", { name: i18n.t("tasks:toolbar.clearDone") }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(lastMessage()).toBe(i18n.t(key, { count: 2 }));
    if (includeFailed) {
      expect(lastMessage()).toContain("失败记录连同日志一起删除");
      expect(lastMessage()).not.toContain("失败的、排队中和运行中的任务不动");
    }
  });
});
