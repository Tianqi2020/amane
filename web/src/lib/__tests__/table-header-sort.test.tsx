// (fork) 115 网盘与转码各表点表头排序: 请求带 sort / order 且回第 1 页, 换页签不带过去, 改排序清掉勾选.
import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ComponentType, ReactNode } from "react";
import { beforeEach, describe, expect, it, onTestFinished } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { Cloud115BatchesTab } from "@/components/cloud115/batches-tab";
import { Cloud115FilesTab } from "@/components/cloud115/files-tab";
import { Cloud115OriginalsTab } from "@/components/cloud115/originals-tab";
import { Cloud115PlanTab } from "@/components/cloud115/plan-tab";
import { Cloud115SourcesTab } from "@/components/cloud115/sources-tab";
import { Cloud115TransfersTab } from "@/components/cloud115/transfers-tab";
import { TranscodeOriginalsTab } from "@/components/transcode/originals-tab";
import { TranscodeQueueTab } from "@/components/transcode/queue-tab";
import { Route as Cloud115Route } from "@/routes/cloud115";
import { Route as TranscodeRoute } from "@/routes/transcode";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
// jsdom 没有实现, 列表换页时会调.
Element.prototype.scrollTo ??= () => {};

const AT = "2026-12-22T00:00:00Z";

const original = {
  id: 1,
  number: "ABC-001",
  number_picked: false,
  version: "DMM-原版",
  packing: "rar",
  status: "problem",
  step: "new",
  folder: "/片",
  path: "/片/1.rar",
  size: 1000,
  volumes: 1,
  updated_at: AT,
  can_accept: false,
  can_undo: false,
};

const transfer = {
  id: 1,
  kind: "upload",
  status: "problem",
  number: "ABC-001",
  size: 1000,
  places: [],
  created_at: AT,
  updated_at: AT,
  can_retry: true,
  can_cancel: true,
  can_change_post: false,
  can_accept: false,
  can_fetch: false,
};

const transcoding = {
  id: 1,
  origin: "folder",
  status: "problem",
  number: "ABC-001",
  source: "/取回/ABC-001.mp4",
  source_size: 4000,
  created_at: AT,
  can_retry: true,
  can_restart: false,
  can_cancel: true,
  can_top: false,
  can_recompare: false,
  can_replace: false,
  can_restore: false,
  half_done: false,
  can_upload: false,
};

const found = (name: string, size: number) => ({
  path: `/取回/${name}.mp4`,
  size,
  number: name,
  transcoded: false,
  library_size: null,
  status: null,
});

const many = (items: unknown[]) => ({ items, total: 120 });

const REPLIES: Record<string, unknown> = {
  "/api/cloud115/status": {
    login: null,
    scanning: false,
    applying: false,
    include_paths: ["/片"],
    archive_root: "Amane",
  },
  "/api/cloud115/files": many([]),
  "/api/cloud115/sources": {
    ready: true,
    choices: [],
    folders: [{ path: "/片", name: "片", files: 1, versions: {}, undecided: 0, expandable: false }],
    total: 120,
    undecided: 0,
    rules: [],
  },
  "/api/cloud115/plan": {
    ready: true,
    counts: {},
    sizes: {},
    view: "junk",
    ...many([{ file: { id: "1", path: "/片/a.url", size: 1 }, reason: "junk_extension" }]),
  },
  "/api/cloud115/batches": many([]),
  "/api/cloud115/repack/status": {
    running: false,
    phase: "off",
    download_rate: 0,
    upload_rate: 0,
    uploaded_24h: 0,
    daily_limit: 0,
    counts: { problem: 1 },
    sizes: {},
    problems: {},
  },
  "/api/cloud115/repack/originals": many([original]),
  "/api/cloud115/jobs/status": {
    phase: "idle",
    counts: { problem: 1 },
    download_rate: 0,
    upload_rate: 0,
    unsent_films: 0,
    unsent_size: 0,
    upload_discards: false,
    fetch_folder: "",
    cloud_folder: "",
  },
  "/api/cloud115/jobs": many([transfer]),
  "/api/cloud115/jobs/left-behind": { folder: "", films: 0, size: 0, places: [] },
  "/api/cloud115/jobs/cloud-left-behind": { folder: "", films: 0, size: 0, places: [] },
  "/api/transcode/status": {
    phase: "idle",
    counts: { problem: 1 },
    replaceable: 0,
    unsent: 0,
    restorable: 0,
    near_source: 0,
    remind_size_percent: 80,
    source_size: 0,
    output_size: 0,
    output_folder: "/转好的",
    replaced_folder: "/换下来的",
    source_folder: "",
    turning: 0,
    turn_problems: 0,
    upload_replaced: false,
  },
  "/api/transcode": many([transcoding]),
  "/api/transcode/originals": {
    folders: ["/取回"],
    items: [found("ABC-001", 100), found("ABC-002", 300), found("ABC-003", 200)],
  },
};

const sent: URL[] = [];

beforeEach(() => {
  sent.length = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const url = new URL(request.url);
      sent.push(url);
      return new Response(JSON.stringify(REPLIES[url.pathname] ?? {}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
});

const open = (element: ReactNode, address: string) =>
  renderAt(
    address,
    <QueryClientProvider client={new QueryClient()}>{element}</QueryClientProvider>,
  );
const click = async (element: HTMLElement) => {
  await act(async () => {
    fireEvent.click(element);
  });
};
const header = (label: string) => screen.findByRole("button", { name: label });
const lastQuery = (path: string) => sent.filter((url) => url.pathname === path).at(-1);

describe("服务端分页的表", () => {
  it.each<[ComponentType, string, [string, string][]]>([
    [
      Cloud115FilesTab,
      "/api/cloud115/files",
      [
        ["files.name", "name"],
        ["files.number", "number"],
        ["files.size", "size"],
      ],
    ],
    [
      Cloud115SourcesTab,
      "/api/cloud115/sources",
      [
        ["sources.folder", "folder"],
        ["sources.files", "files"],
      ],
    ],
    [
      Cloud115PlanTab,
      "/api/cloud115/plan",
      [
        ["plan.file", "file"],
        ["plan.result", "result"],
        ["plan.size", "size"],
      ],
    ],
    [
      Cloud115BatchesTab,
      "/api/cloud115/batches",
      [
        ["batches.time", "time"],
        ["batches.content", "content"],
        ["batches.state", "status"],
      ],
    ],
    [
      Cloud115OriginalsTab,
      "/api/cloud115/repack/originals",
      [
        ["files.number", "number"],
        ["repack.statusLabel", "status"],
        ["repack.folder", "folder"],
        ["files.size", "size"],
        ["repack.video", "video"],
        ["repack.updated", "updated_at"],
      ],
    ],
    [
      Cloud115TransfersTab,
      "/api/cloud115/jobs",
      [
        ["files.number", "number"],
        ["transfers.what", "kind"],
        ["repack.statusLabel", "status"],
        ["files.size", "size"],
        ["repack.updated", "updated_at"],
      ],
    ],
    [
      TranscodeQueueTab,
      "/api/transcode",
      [
        ["table.film", "number"],
        ["table.status", "status"],
        ["table.original", "source_size"],
        ["table.result", "output_size"],
        ["table.library", "verdict"],
      ],
    ],
  ])("%# 点表头带上排序并回第 1 页", async (Tab, path, columns) => {
    for (const [label, field] of columns) {
      const { history } = await open(<Tab />, "/page?page=2");
      await click(await header(label));
      await waitFor(() => expect(lastQuery(path)?.searchParams.get("sort")).toBe(field));
      expect(lastQuery(path)?.searchParams.get("offset")).toBe("0");
      expect(history.location.search).not.toContain("page=");
      await click(await header(label));
      await waitFor(() => expect(lastQuery(path)?.searchParams.get("order")).toBe("desc"));
      await click(await header(label));
      await waitFor(() => expect(history.location.search).not.toContain("sort="));
      cleanup();
    }
  });

  it.each<[ComponentType, string]>([
    [Cloud115OriginalsTab, "repack.statusLabel"],
    [Cloud115TransfersTab, "repack.statusLabel"],
    [TranscodeQueueTab, "table.status"],
  ])("%# 改排序清掉勾选", async (Tab, label) => {
    await open(<Tab />, "/page");
    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    const checked = () =>
      screen.getAllByRole<HTMLInputElement>("checkbox").filter((box) => box.checked);
    expect(checked().length).toBeGreaterThan(0);
    await click(await header(label));
    await waitFor(() => expect(checked()).toHaveLength(0));
  });
});

describe("挑原档 (一次取全, 在前端排)", () => {
  const names = () => screen.getAllByText(/^ABC-00\d\.mp4$/).map((element) => element.textContent);

  it("整张表按所选列排, 改排序清掉勾选", async () => {
    const { history } = await open(<TranscodeOriginalsTab />, "/page?page=2");
    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    await click(await header("originals.size"));
    expect(names()).toEqual(["ABC-001.mp4", "ABC-003.mp4", "ABC-002.mp4"]);
    expect(history.location.search).not.toContain("page=");
    await click(await header("originals.size"));
    expect(names()).toEqual(["ABC-002.mp4", "ABC-003.mp4", "ABC-001.mp4"]);
    const boxes = screen.getAllByRole<HTMLInputElement>("checkbox");
    expect(boxes.some((box) => box.checked)).toBe(false);
  });

  it("翻页保留勾选", async () => {
    const few = REPLIES["/api/transcode/originals"];
    onTestFinished(() => {
      REPLIES["/api/transcode/originals"] = few;
    });
    const items = Array.from({ length: 60 }, (_, at) => found(`ABC-${100 + at}`, at + 1));
    REPLIES["/api/transcode/originals"] = { folders: ["/取回"], items };
    await open(<TranscodeOriginalsTab />, "/page");
    const checked = () =>
      screen.getAllByRole<HTMLInputElement>("checkbox").filter((box) => box.checked);
    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    expect(checked()).toHaveLength(51);
    await click(await screen.findByRole("button", { name: "2" }));
    await waitFor(() => expect(checked()).toHaveLength(0));
    await click(await screen.findByRole("button", { name: "1" }));
    await waitFor(() => expect(checked()).toHaveLength(51));
  });
});

describe("换页签", () => {
  it.each([
    [Cloud115Route, "/page?tab=files&sort=size&order=desc", "sections.transfer"],
    [TranscodeRoute, "/page?sort=number&order=desc", "tabs.originals"],
  ])("%# 排序不带到另一张表", async (route, address, tab) => {
    const Page = route.options.component as ComponentType;
    const { history } = await open(<Page />, address);
    await click(await screen.findByRole("tab", { name: tab }));
    await waitFor(() => expect(history.location.search).toContain("tab="));
    expect(history.location.search).not.toContain("sort=");
    expect(history.location.search).not.toContain("order=");
  });
});
