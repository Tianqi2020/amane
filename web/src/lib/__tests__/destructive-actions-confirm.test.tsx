// (fork) Q449: 会挪文件、删记录、写账号的按钮先确认.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { BackupDetails } from "@/components/data-usage/backup-details";
import { DiffSection } from "@/components/javlibrary-sync/diff-section";
import { SystemAlertsBanner } from "@/components/layout/system-alerts-banner";
import { LineagePanel } from "@/components/lineage/lineage-panel";
import { AffectedFilmsCard } from "@/components/provenance/affected-films-card";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollIntoView ??= () => {};

let posts: { path: string; body: unknown }[] = [];
let replies: Record<string, unknown> = {};

beforeEach(() => {
  posts = [];
  replies = {};
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      const text = request.method === "GET" ? "" : await request.text();
      if (request.method !== "GET") posts.push({ path, body: text ? JSON.parse(text) : null });
      return new Response(JSON.stringify(replies[path] ?? {}), {
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
});

const open = (element: ReactElement) =>
  renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmHost />
      {element}
    </QueryClientProvider>,
  );
const click = async (element: Element) => {
  await act(async () => {
    fireEvent.click(element);
  });
};
const inDialog = async (name: RegExp) =>
  within(await screen.findByRole("dialog")).findByRole("button", { name });

/** 点了只出确认框, 确认后才发请求. */
async function confirmsFirst(trigger: Element, name: RegExp, path: string) {
  const sent = () => posts.filter((call) => call.path.endsWith(path));
  await click(trigger);
  const go = await inDialog(name);
  expect(sent()).toEqual([]);
  await click(go);
  await waitFor(() => expect(sent()).toHaveLength(1));
}

describe("会改动东西的按钮先确认", () => {
  it("受影响的片: 写 NFO 这一步", async () => {
    replies["/api/provenance/summary"] = {
      code_version: "1",
      stages: [{ stage: "nfo_write", stale_settings: 1, stale_code: 0 }],
    };
    replies["/api/provenance/stale"] = {
      items: [{ metadata_id: 1, number: "ABC-001", recorded_at: null, changed_keys: [] }],
      total: 1,
    };
    replies["/api/provenance/redo"] = {
      dispatched: 1,
      already_queued: 0,
      no_file: 0,
      missing: 0,
    };
    await open(<AffectedFilmsCard />);
    await click(await screen.findByText("provenance.title"));
    await click(screen.getByText("provenance.show"));
    await click(await screen.findByRole("checkbox", { name: "ABC-001" }));
    const redo = screen.getByRole("button", { name: /provenance\.redo/ });
    await confirmsFirst(redo, /provenance\.redo/, "/provenance/redo");
  });

  it.each(["to_cloud", "to_local"])("JavLibrary 差异选中的: %s", async (action) => {
    replies["/api/javlibrary-sync/diffs"] = {
      cloud_read_at: "2026-12-28T00:00:00Z",
      pending_total: 0,
      pending_writes: 0,
      items: [
        {
          number: "ABC-001",
          category: "watched_cloud_only",
          local: {},
          cloud: {},
          notes: [],
          skipped: false,
          actions: ["to_cloud", "to_local"],
        },
      ],
      total: 1,
      counts: { watched_cloud_only: 1 },
      actionable: { watched_cloud_only: 1 },
      sync_all: {},
    };
    await open(<DiffSection />);
    await click(await screen.findByRole("checkbox", { name: /selectRow/ }));
    const button = screen.getByRole("button", {
      name: `javlibrarySync.diffs.action.${action}`,
    });
    await confirmsFirst(button, /confirm\.submit/, "/javlibrary-sync/decisions");
  });

  it("备份「不用再找」", async () => {
    replies["/api/data-usage/backups"] = {
      entries: [],
      warnings: [{ code: "sealed_missing", target: "amane-1.db", params: {} }],
      recent: [],
      trash: [],
      sealed: [],
      auto_enabled: true,
      cleanup_enabled: true,
    };
    await open(<BackupDetails />);
    const forget = await screen.findByRole("button", { name: "backups.sealed.forget" });
    await click(forget);
    const go = await inDialog(/backups\.sealed\.forget/);
    expect(posts).toEqual([]);
    await click(go);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]?.body).toEqual({ name: "amane-1.db" });
  });

  it("拿不准项「点掉」", async () => {
    replies["/api/system/alerts"] = {
      items: [
        {
          key: "manual_ops_recovered",
          code: "manual_ops_recovered",
          severity: "warning",
          params: { kept: "1", offline: "0", finished: "0", reverted: "0", detail: "" },
        },
      ],
    };
    await open(<SystemAlertsBanner />);
    const dismiss = await screen.findByRole("button", {
      name: /manualOpsRecovered\.dismiss/,
    });
    await click(dismiss);
    const go = await inDialog(/manualOpsRecovered\.dismiss/);
    expect(posts).toEqual([]);
    await click(go);
    await waitFor(() => expect(posts).toHaveLength(1));
  });

  it("来源追溯「重刮」", async () => {
    replies["/api/lineage/trace"] = {
      rows: [
        {
          id: 1,
          number: "ABC-001",
          variant: "",
          field: "title",
          item_index: 0,
          value: "x",
          origin: "site",
          source_key: "javdb",
          verdict: "excluded",
          duration_relation: null,
          basis: null,
          product_key: null,
          locked: false,
          judged_at: "2026-12-28T00:00:00Z",
          written_at: "2026-12-28T00:00:00Z",
          superseded_at: null,
          payload_sha256: null,
          task_id: null,
          later_verdicts: [],
        },
      ],
      by_number: {},
      by_field: {},
      truncated: false,
      suspect_sites: { "ABC-001": ["javdb"] },
      issues: [],
    };
    replies["/api/lineage/rescrape"] = { submitted: 1, missing: 0, task_ids: [1] };
    await open(<LineagePanel search={{ run: "barred" }} onSearchChange={() => {}} />);
    const rescrape = await screen.findByRole("button", { name: /rescrape\.button/ });
    await confirmsFirst(rescrape, /rescrape\.button/, "/rescrape");
  });
});
