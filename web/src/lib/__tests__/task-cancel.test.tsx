// (fork) 任务页按请求 / 逐部勾选取消: 发出去的请求体.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { TaskGroupItem, TaskListItem } from "@/client/types.gen";
import { GroupCancelDialog } from "@/components/task/group-cancel-dialog";
import { FilmCancelBar, useFilmSelection } from "@/components/task/group-film-selection";
import { confirm } from "@/lib/confirm";
import { renderAt } from "./route-harness";

vi.mock("@/lib/confirm", () => ({ confirm: vi.fn(async () => true) }));

const bodies: unknown[] = [];

beforeEach(() => {
  bodies.length = 0;
  vi.mocked(confirm).mockResolvedValue(true);
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      bodies.push(JSON.parse(await req.text()));
      return new Response(JSON.stringify({ affected: 1 }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
});

const zero = { queued: 0, running: 0, done: 0, failed: 0 };

const group: TaskGroupItem = {
  id: 7,
  kind: "batch_submit",
  status: "active",
  created_at: "2026-12-20T00:00:00Z",
  total: 5,
  counts: { ...zero, queued: 4, running: 1 },
  percent: 0,
  phases: { scrape: zero, organize: zero, actor: zero, other: zero },
  active_types: [
    { type: "scrape", queued: 2, running: 1 },
    { type: "actor_overview_translate", queued: 2, running: 0 },
  ],
};

async function show(ui: ReactNode) {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );
}

async function click(el: HTMLElement | null) {
  await act(async () => {
    el?.click();
    await new Promise((r) => setTimeout(r, 30));
  });
}

describe("GroupCancelDialog: 按类型勾选取消一个请求", () => {
  it.each([
    { uncheck: [], body: { action: "cancel", group_id: 7 } },
    { uncheck: [1], body: { action: "cancel", group_id: 7, type: ["scrape"] } },
  ])("取消勾选 $uncheck 时发 $body", async ({ uncheck, body }) => {
    await show(<GroupCancelDialog group={group} opened onClose={() => {}} />);
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes).toHaveLength(2);
    for (const i of uncheck) await click(boxes[i]);
    await click(screen.getByText("groupCancel.submit").closest("button"));
    expect(bodies).toEqual([body]);
  });

  it("全部取消勾选时不能提交", async () => {
    await show(<GroupCancelDialog group={group} opened onClose={() => {}} />);
    for (const box of screen.getAllByRole("checkbox")) await click(box);
    const submit = screen.getByText("groupCancel.submit").closest("button");
    expect(submit?.disabled).toBe(true);
    await click(submit);
    expect(bodies).toEqual([]);
  });
});

const task = (id: number, status: TaskListItem["status"], pending = 0): TaskListItem => ({
  id,
  type: "scrape",
  status,
  pending_descendants: pending,
});

function Bar({ items }: { items: TaskListItem[] }) {
  const films = useFilmSelection();
  return <FilmCancelBar items={items} films={films} />;
}

describe("FilmCancelBar: 逐部勾选取消", () => {
  it("本页全选只勾还有东西可取消的行, 取消时连同后续", async () => {
    await show(
      <Bar items={[task(1, "queued"), task(2, "done", 1), task(3, "done"), task(4, "failed")]} />,
    );
    await click(screen.getByLabelText("groupCancel.selectPage"));
    await click(screen.getByText("groupCancel.cancelSelected").closest("button"));
    expect(bodies).toEqual([{ action: "cancel", task_ids: [1, 2], include_descendants: true }]);
  });

  it("确认框点返回时不发请求", async () => {
    vi.mocked(confirm).mockResolvedValue(false);
    await show(<Bar items={[task(1, "running")]} />);
    await click(screen.getByLabelText("groupCancel.selectPage"));
    await click(screen.getByText("groupCancel.cancelSelected").closest("button"));
    expect(bodies).toEqual([]);
  });

  it("没有可取消的行时不显示", async () => {
    await show(<Bar items={[task(3, "done"), task(4, "failed")]} />);
    expect(screen.queryByText("groupCancel.cancelSelected")).toBeNull();
  });
});
