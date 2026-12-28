import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { SourcesPurgeModal } from "@/components/data-usage/sources-purge-modal";
import { renderAt } from "./route-harness";

// jsdom 没有 ResizeObserver, 回收包表格的横向滚动容器要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

const preview = {
  dry_run: true,
  page_fetches: 2,
  snapshots: 1,
  ids_digest: "d",
  samples: [{ id: 7, site_key: "r18dev:jp", subject_key: "ABC-001", url: "r18dev://movie/x" }],
};

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });

const tick = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

const button = (text: string) => screen.getByText(text).closest("button") as HTMLButtonElement;

describe("重复页面记录清理", () => {
  it("删除进行中锁住弹窗; 确认前写明回收包和保留期", async () => {
    let finish: (response: Response) => void = () => {};
    const sent: unknown[] = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string, init?: RequestInit) => {
        const req = input instanceof Request ? input : new Request(String(input), init);
        if (req.url.endsWith("/duplicate-pages/preview")) return json(preview);
        if (req.url.endsWith("/duplicate-pages/remove")) {
          sent.push(JSON.parse(await req.text()));
          return new Promise<Response>((resolve) => {
            finish = resolve;
          });
        }
        return json({ purges: [], trash_retention_days: 30, unrecorded_packages: [] });
      }) as typeof fetch,
    });
    const onClose = vi.fn();
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SourcesPurgeModal opened onClose={onClose} />
      </QueryClientProvider>,
    );
    const click = async (text: string) => {
      await act(async () => {
        screen.getByText(text).click();
      });
      await tick();
    };

    await click("sourcesPurge.duplicates.preview");
    const found = screen.getByTestId("page-dedupe-preview").textContent;
    expect(found).toContain("ABC-001");
    expect(found).toContain("sourcesPurge.duplicates.recovery");
    expect(found).toContain("sourcesPurge.duplicates.keptDays");
    expect(button("sourcesPurge.preview").disabled).toBe(false);

    await click("sourcesPurge.duplicates.confirm");
    expect(sent).toEqual([{ page_fetches: 2, ids_digest: "d" }]);
    expect(button("sourcesPurge.preview").disabled).toBe(true);
    expect(button("sourcesPurge.duplicates.preview").disabled).toBe(true);
    await act(async () => {
      document.activeElement?.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
      );
    });
    expect(onClose).not.toHaveBeenCalled();

    await act(async () => {
      finish(json({ ...preview, dry_run: false, purge_id: 1, archive_path: "purged-x.tar.zst" }));
    });
    await tick();
    expect(button("sourcesPurge.preview").disabled).toBe(false);
  });
});

describe("「搜不到」旧搜索页的清理", () => {
  it("只有页面记录可清时能确认; 这类回收包有标题", async () => {
    const sent: unknown[] = [];
    const report = {
      dry_run: true,
      cutoff: "2026-06-01T00:00:00+00:00",
      retention_days: 183,
      scope: "superseded_only",
      snapshots: 0,
      seen: 0,
      page_fetches: 3,
      pages: 2,
      resource_fetches: 0,
      bytes: 10,
      ids_digest: "d",
      kept_in_use: 0,
      kept_in_use_hashes: 0,
    };
    const entry = {
      ...report,
      id: 1,
      created_at: "2026-12-01T00:00:00+00:00",
      action: "purge",
      status: "available",
      scope: "miss_pages",
      archive_path: "purged-x.tar.zst",
      archive_exists: true,
    };
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: (async (input: Request | string, init?: RequestInit) => {
        const req = input instanceof Request ? input : new Request(String(input), init);
        if (req.url.endsWith("/sources/purge")) {
          sent.push(JSON.parse(await req.text()));
          return json(report);
        }
        return json({ purges: [entry], trash_retention_days: 30, unrecorded_packages: [] });
      }) as typeof fetch,
    });
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <SourcesPurgeModal opened onClose={() => {}} />
      </QueryClientProvider>,
    );
    await tick();
    expect(screen.getByText("sourcesPurge.missPagesTitle")).toBeTruthy();
    await act(async () => {
      screen.getByText("sourcesPurge.preview").click();
    });
    await tick();
    expect(sent).toEqual([{ dry_run: true }]);
    expect(button("sourcesPurge.confirm").disabled).toBe(false);
  });
});
