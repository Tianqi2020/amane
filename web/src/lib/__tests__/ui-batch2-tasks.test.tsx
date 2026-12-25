// (fork) 备份告警有去处理的按钮; 恢复横幅在时不重复说「已暂停」; 拆分演员先确认.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SystemAlertsBanner } from "@/components/layout/system-alerts-banner";
import { UnresolvedReviews } from "@/components/reviews/unresolved-reviews";
import { TaskGroupPanel } from "@/components/task/task-group-panel";
import { PausedBanner } from "@/components/task/paused-banner";
import i18n from "@/i18n";
import { ConfirmHost } from "@/lib/confirm";
import { Notifications } from "@mantine/notifications";
import { renderAt } from "./route-harness";

const queries: string[] = [];

function serve(route: (path: string) => unknown): string[] {
  const asked: string[] = [];
  queries.length = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      asked.push(url.pathname);
      queries.push(url.search);
      return new Response(JSON.stringify(route(url.pathname)), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  return asked;
}

const show = (node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);

beforeEach(() => {
  // jsdom 没有 ResizeObserver, 分段控件要用.
  window.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  document.body.innerHTML = "";
});

describe("备份告警", () => {
  it.each(["database_backup_cleanup", "database_backup_disk"])(
    "%s 带去占用页的链接",
    async (code) => {
      serve(() => ({ items: [{ key: code, code, severity: "warning", params: {} }] }));
      await show(<SystemAlertsBanner />);
      const link = await screen.findByRole("link", {
        name: i18n.t("common:systemAlerts.repackStopped.open"),
      });
      expect(link.getAttribute("href")).toContain("/data");
    },
  );
});

describe("PausedBanner", () => {
  const worker = { paused: true, paused_at: "2026-01-02T03:04:05Z", paused_by: "user" };
  const text = () =>
    i18n.t("tasks:worker.pausedByUser", { time: new Date(worker.paused_at).toLocaleString() });

  it.each([false, true])("恢复横幅待决定=%s", async (pending) => {
    const asked = serve((path) => (path.endsWith("/resume") ? { pending } : worker));
    await show(<PausedBanner />);
    await waitFor(() => expect(asked.length).toBe(2));
    if (pending) {
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(screen.queryByText(text())).toBeNull();
    } else {
      expect(await screen.findByText(text())).toBeTruthy();
    }
  });
});

describe("待处理: 拆分演员", () => {
  it("确认后才发请求, 拆完能撤销", async () => {
    const item = { kind: "actor_field", tab: "unresolved", ref_id: 5, detail: "d", split: true };
    const film = { metadata_id: 1, number: "ABC-001", release: "none", items: [item] };
    const asked = serve((path) =>
      path.endsWith("/split")
        ? { id: 5, status: "resolved", batch_id: "split-1-ab" }
        : path.endsWith("/revert")
          ? { reverted: 1, skipped: [] }
          : { films: [film], total: 1 },
    );
    await show(
      <>
        <UnresolvedReviews />
        <ConfirmHost />
        <Notifications />
      </>,
    );
    const click = async (name: string) => {
      const button = await screen.findByRole("button", { name });
      await act(async () => button.click());
    };
    await click(i18n.t("nfoReviews:unresolved.expand"));
    await click(i18n.t("nfoReviews:unresolved.splitActor"));
    expect(await screen.findByText(i18n.t("nfoReviews:unresolved.splitConfirm"))).toBeTruthy();
    expect(asked.some((path) => path.endsWith("/split"))).toBe(false);
    const confirm = screen.getAllByRole("button", {
      name: i18n.t("nfoReviews:unresolved.splitActor"),
    });
    await act(async () => confirm[confirm.length - 1].click());
    await waitFor(() => expect(asked.some((path) => path.endsWith("/split"))).toBe(true));
    await click(i18n.t("nfoReviews:unresolved.splitUndo"));
    await waitFor(() => expect(asked).toContain("/api/actors/withdraw-batches/split-1-ab/revert"));
    expect(await screen.findByText(i18n.t("nfoReviews:unresolved.splitUndone"))).toBeTruthy();
  });
});

describe("按请求: 有问题开关", () => {
  it("分组里没有计数也显示, 点了带 has_warnings", async () => {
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
      path.endsWith("/tasks") ? { items: [], total: 0 } : { items: [group], total: 1 },
    );
    await show(<TaskGroupPanel />);
    const expand = await waitFor(() => {
      const found = document.querySelector<HTMLButtonElement>("button[aria-expanded]");
      if (found == null) throw new Error("分组行还没出来");
      return found;
    });
    await act(async () => expand.click());
    const toggle = await screen.findByRole("button", { name: i18n.t("tasks:warnings.filter") });
    await act(async () => toggle.click());
    await waitFor(() =>
      expect(queries.some((query) => query.includes("has_warnings=true"))).toBe(true),
    );
  });
});
