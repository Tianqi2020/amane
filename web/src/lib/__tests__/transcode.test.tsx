import { notifications } from "@mantine/notifications";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { TranscodeItem, TranscodeOriginal, TranscodeStatusResponse } from "@/client/types.gen";
import { percentOf, pictureFacts, sizeOf, splitPath } from "@/components/transcode/format";
import { TranscodeOriginalsTab } from "@/components/transcode/originals-tab";
import { TranscodeQueueTab } from "@/components/transcode/queue-tab";
import { TranscodeReplaceTab } from "@/components/transcode/replace-tab";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};

const IDLE: TranscodeStatusResponse = {
  phase: "idle",
  stopped: null,
  error: null,
  counts: {},
  replaceable: 0,
  unsent: 0,
  restorable: 0,
  near_source: 0,
  remind_size_percent: 80,
  source_size: 0,
  output_size: 0,
  progress: null,
  output_folder: "/转好的",
  replaced_folder: "/换下来的",
  source_folder: "",
  turning: 0,
  turn_problems: 0,
  upload_replaced: false,
};

const job = (id: number, changes: Partial<TranscodeItem>): TranscodeItem => ({
  id,
  origin: "folder",
  status: "done",
  number: `ABC-00${id}`,
  metadata_id: null,
  cd: null,
  version: null,
  source: `/取回/ABC-00${id}.mp4`,
  source_size: 4000,
  picture: null,
  cq: null,
  estimate: null,
  problem: null,
  detail: null,
  wait_until: null,
  output: null,
  output_size: null,
  near_source: false,
  score: null,
  verdict: null,
  compare: null,
  replaced_at: null,
  kept: null,
  uploaded_at: null,
  created_at: "2026-12-24T00:00:00Z",
  finished_at: null,
  can_retry: false,
  can_restart: false,
  can_cancel: false,
  can_top: false,
  can_recompare: false,
  can_replace: false,
  can_restore: false,
  half_done: false,
  can_upload: false,
  turn_stage: null,
  turn_back: false,
  turn_problem: "",
  can_continue: false,
  can_abandon: false,
  ...changes,
});

const original = (name: string, changes: Partial<TranscodeOriginal>): TranscodeOriginal => ({
  path: `/取回/${name}.mp4`,
  size: 4000,
  number: name,
  cd: null,
  version: null,
  transcoded: false,
  fetched: true,
  library_size: null,
  status: null,
  ...changes,
});

const sent: { method: string; path: string; body: unknown }[] = [];
let status: TranscodeStatusResponse;
let jobs: TranscodeItem[];
let originals: { folders: string[]; items: TranscodeOriginal[] };
let replies: Record<string, unknown>;

beforeEach(() => {
  sent.length = 0;
  status = IDLE;
  jobs = [];
  replies = {};
  originals = { folders: ["/取回"], items: [] };
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const url = new URL(request.url);
      const text = request.method === "GET" ? "" : await request.text();
      const path = url.pathname.replace("/api/transcode", "");
      sent.push({
        method: request.method,
        path: path + url.search,
        body: text === "" ? null : JSON.parse(text),
      });
      const bodies: Record<string, unknown> = {
        "/status": status,
        "/originals": originals,
        "/replace": { task_id: 3 },
        "/restore": { task_id: 4 },
        ...replies,
      };
      const listed = request.method === "GET" && path === "";
      return new Response(
        JSON.stringify(
          listed ? { items: jobs, total: jobs.length } : (bodies[path] ?? { changed: 1 }),
        ),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    },
  });
});

const open = (element: ReactElement, address = "/page") =>
  renderAt(
    address,
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmHost />
      {element}
    </QueryClientProvider>,
  );
const posts = () => sent.filter((call) => call.method !== "GET" && call.path !== "/originals");
const click = async (element: HTMLElement) => {
  await act(async () => {
    fireEvent.click(element);
  });
};
const rowOf = async (text: string) => {
  const row = (await screen.findByText(text)).closest("tr");
  if (row === null) throw new Error(`没有「${text}」这一行`);
  return within(row);
};

describe("显示小件", () => {
  it.each([
    ["C:\\片\\ABC-001\\a.mp4", "C:\\片\\ABC-001", "a.mp4"],
    ["/片/ABC-001/a.mp4", "/片/ABC-001", "a.mp4"],
    ["a.mp4", "", "a.mp4"],
    ["", "", ""],
  ])("拆开路径 %s", (path, folder, name) => {
    expect(splitPath(path)).toEqual({ folder, name });
  });

  it.each([
    [
      { codec: "h264", width: 1920, height: 1080, fps: 59.94006, bitrate: 6_040_000 },
      "H264 · 1920x1080 · 59.94 fps · 6.0 Mbps",
    ],
    [{ codec: "hevc", width: 3840, height: 2160, fps: 30 }, "H265 · 3840x2160 · 30 fps"],
    [{ codec: "wmv3", width: 0, height: 0, fps: 0, bitrate: 0 }, "WMV3"],
  ])("画面 %#", (picture, expected) => {
    expect(pictureFacts(picture)).toBe(expected);
  });

  it("原档大小不知道时不写百分比", () => {
    expect(percentOf(5, 0)).toBeNull();
    expect(sizeOf(1024, 0)).toBe("1.0 KB");
    expect(sizeOf(1024, 2048)).toBe("1.0 KB (50%)");
  });
});

describe("队列", () => {
  it.each<[string, Partial<TranscodeStatusResponse>, RegExp]>([
    ["没有要转的", {}, /^phase\.idle$/],
    [
      "有问题的、可以换的分开数",
      { phase: "gpu_busy", counts: { pending: 2, waiting: 1, problem: 4 }, replaceable: 5 },
      /^phase\.gpu_busy · card\.todo .*card\.problems .*card\.replaceable/,
    ],
    [
      "和原档差不多大的另外数",
      { replaceable: 2, near_source: 1 },
      /^phase\.idle · card\.replaceable.* · card\.nearSource/,
    ],
    [
      "省了多少",
      { counts: { done: 2 }, source_size: 4000, output_size: 1000 },
      /^phase\.idle · card\.saved/,
    ],
  ])("一行状态: %s", async (_name, changes, line) => {
    status = { ...IDLE, ...changes };
    open(<TranscodeQueueTab />);
    expect((await screen.findByTestId("transcode-line")).textContent).toMatch(line);
  });

  it("没有和原档差不多大的时状态里不提", async () => {
    open(<TranscodeQueueTab />);
    expect((await screen.findByTestId("transcode-line")).textContent).not.toMatch(
      /card\.nearSource/,
    );
  });

  it.each([
    ["和原档差不多大的带提醒", true],
    ["小得多的不带", false],
  ])("结果一栏: %s", async (_name, near) => {
    jobs = [job(1, { output_size: near ? 3600 : 1000, near_source: near })];
    open(<TranscodeQueueTab />);
    const row = await rowOf("ABC-001");
    expect(row.queryByText("table.nearSource") !== null).toBe(near);
  });

  it("自己停下的写明原因, 点继续", async () => {
    status = { ...IDLE, phase: "paused", stopped: "disk_full", error: "剩 0 GB" };
    open(<TranscodeQueueTab />);
    expect(await screen.findByText(/card\.stopped.*剩 0 GB/)).toBeTruthy();
    await click(await screen.findByRole("button", { name: /card\.resume/ }));
    expect(posts().map((call) => call.path)).toEqual(["/resume"]);
  });

  it("用户停下的不写原因; 没选输出文件夹时可以当场选", async () => {
    status = { ...IDLE, phase: "paused", output_folder: "" };
    open(<TranscodeQueueTab />);
    expect(await screen.findByText(/folder\.output_folder\.unset/)).toBeTruthy();
    expect(screen.queryByText(/card\.stopped/)).toBeNull();
  });

  it("正在编码的写出做了多少、还要多久", async () => {
    const progress = { job_id: 1, name: "ABC-001", stage: "encoding", fps: 100 } as const;
    status = { ...IDLE, phase: "working", progress: { ...progress, done: 6000, total: 24_000 } };
    jobs = [job(1, { status: "working", cq: 27 })];
    open(<TranscodeQueueTab />);
    const row = await rowOf("ABC-001");
    expect(row.getByText(/stage\.encoding · 25% · card\.speed.* · card\.left/)).toBeTruthy();
  });

  it.each<[string, Partial<TranscodeItem>, RegExp, string, unknown]>([
    [
      "有问题的重试",
      { status: "problem", problem: "mismatch", can_retry: true },
      /actions\.retry/,
      "/retry",
      { ids: [1] },
    ],
    [
      "没开始的取消不用确认",
      { status: "pending", can_cancel: true },
      /actions\.cancel/,
      "/cancel",
      { ids: [1] },
    ],
  ])("%s", async (_name, changes, action, path, body) => {
    jobs = [job(1, changes)];
    open(<TranscodeQueueTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: action }));
    expect(posts()).toEqual([{ method: "POST", path, body }]);
  });

  it.each([
    ["取消", false],
    ["确认", true],
  ])("转好的从头转要先确认: %s", async (_name, agree) => {
    jobs = [job(1, { cq: 27, can_restart: true })];
    open(<TranscodeQueueTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: /actions\.restart/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/confirm\.restart/)).toBeTruthy();
    expect(posts()).toEqual([]);
    await click(dialog.getByRole("button", { name: agree ? /actions\.restart/ : /cancel/ }));
    expect(posts().map((call) => call.body)).toEqual(agree ? [{ ids: [1], restart: true }] : []);
  });

  it("成批操作只算做得了的", async () => {
    jobs = [
      job(1, { status: "problem", can_retry: true }),
      job(2, { status: "canceled" }),
      job(3, {}),
    ];
    open(<TranscodeQueueTab />);
    await screen.findByText("ABC-001");
    await click(screen.getByRole("checkbox", { name: /table\.selectPage/ }));
    const [retry] = screen.getAllByRole("button", { name: /actions\.retry/ });
    await click(retry);
    expect(posts()).toEqual([{ method: "POST", path: "/retry", body: { ids: [1] } }]);
  });
});

describe("替换片库", () => {
  const ready = job(1, { verdict: "better", can_replace: true, output: "/转好的/a.mp4" });

  it.each([
    ["传到 115 开着时说传上去再删", true],
    ["关着时说旧的只存本机", false],
  ])("确认以后才换; %s", async (_name, upload) => {
    status = { ...IDLE, replaceable: 1, upload_replaced: upload };
    jobs = [ready];
    open(<TranscodeReplaceTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: /actions\.replace/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByText(/confirm\.replaceUpload/) !== null).toBe(upload);
    expect(dialog.queryByText(/confirm\.replaceKeep/) !== null).toBe(!upload);
    expect(posts()).toEqual([]);
    await click(dialog.getByRole("button", { name: /actions\.replace/ }));
    expect(posts()).toEqual([{ method: "POST", path: "/replace", body: { ids: [1] } }]);
  });

  it.each([
    ["不比现有的好时多说一句", "worse", true],
    ["更好时不提", "better", false],
  ] as const)("确认框: %s", async (_name, verdict, told) => {
    status = { ...IDLE, replaceable: 1 };
    jobs = [{ ...ready, verdict }];
    open(<TranscodeReplaceTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: /actions\.replace/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByText(/confirm\.replaceWorse/) !== null).toBe(told);
  });

  it.each([
    ["和原档差不多大时多说一句", true],
    ["小得多时不提", false],
  ])("确认框: %s", async (_name, near) => {
    status = { ...IDLE, replaceable: 1 };
    jobs = [{ ...ready, near_source: near }];
    open(<TranscodeReplaceTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: /actions\.replace/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByText(/confirm\.replaceNear/) !== null).toBe(near);
  });

  it("没选旧文件放在哪时不能换", async () => {
    status = { ...IDLE, replaceable: 1, replaced_folder: "" };
    jobs = [ready];
    open(<TranscodeReplaceTab />);
    const row = await rowOf("ABC-001");
    expect(row.queryByRole("button", { name: /actions\.replace/ })).toBeNull();
    expect(screen.getByText(/folder\.replaced_folder\.unset/)).toBeTruthy();
    await click(row.getByRole("checkbox"));
    expect(screen.getByRole("button", { name: /actions\.replace/ })).toHaveProperty(
      "disabled",
      true,
    );
  });

  it("换好了还没传的: 传和删都要确认", async () => {
    status = { ...IDLE, unsent: 1 };
    jobs = [job(1, { can_upload: true, replaced_at: "2026-12-24T00:00:00Z" })];
    open(<TranscodeReplaceTab />, "/page?view=unsent");
    const row = await rowOf("ABC-001");
    expect(sent.some((call) => call.path.includes("unsent=true"))).toBe(true);
    await click(row.getByRole("button", { name: /actions\.upload/ }));
    expect(posts()).toEqual([]); // 上传写真实 115 账号: 先问
    await click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: /actions\.upload/ }),
    );
    await click(row.getByRole("button", { name: /actions\.drop/ }));
    expect(posts().map((call) => call.path)).toEqual(["/upload"]);
    const dialog = within(await screen.findByRole("dialog"));
    await click(dialog.getByRole("button", { name: /actions\.drop/ }));
    expect(posts().map((call) => call.path)).toEqual(["/upload", "/drop-output"]);
  });

  it.each([
    ["替换", false, "/replace"],
    ["换回", true, "/restore"],
  ])("停下的可以接着做: %s", async (_name, back, path) => {
    status = { ...IDLE, turning: 1, turn_problems: 1 };
    jobs = [
      job(1, {
        turn_stage: "saved",
        turn_back: back,
        turn_problem: "盘满了",
        can_continue: true,
      }),
    ];
    open(<TranscodeReplaceTab />);
    expect(await screen.findByText("盘满了")).toBeTruthy();
    expect(sent.some((call) => call.path.includes("turning=true"))).toBe(true);
    await click(screen.getByRole("button", { name: /actions\.continue/ }));
    expect(posts()).toEqual([{ method: "POST", path, body: { ids: [1] } }]);
  });

  it("不换了: 确认以后才调换回", async () => {
    status = { ...IDLE, turning: 1 };
    jobs = [job(1, { turn_stage: "saved", can_abandon: true })];
    open(<TranscodeReplaceTab />);
    await click(await screen.findByRole("button", { name: /actions\.abandon/ }));
    expect(posts()).toEqual([]);
    const dialog = within(await screen.findByRole("dialog"));
    await click(dialog.getByRole("button", { name: /actions\.abandon/ }));
    expect(posts()).toEqual([{ method: "POST", path: "/restore", body: { ids: [1] } }]);
  });

  it("换过的可以换回旧文件: 单件与成批都先确认", async () => {
    status = { ...IDLE, restorable: 2 };
    const replaced = {
      can_restore: true,
      replaced_at: "2026-12-24T00:00:00Z",
      kept: "/换下来的/a",
    };
    jobs = [job(1, replaced), job(2, { ...replaced, half_done: true })];
    open(<TranscodeReplaceTab />, "/page?view=replaced");
    const row = await rowOf("ABC-002");
    expect(sent.some((call) => call.path.includes("restorable=true"))).toBe(true);
    expect(row.getByText(/table\.halfRestored/)).toBeTruthy();
    expect((await rowOf("ABC-001")).queryByText(/table\.half/)).toBeNull();
    await click(row.getByRole("button", { name: /actions\.restore/ }));
    expect(posts()).toEqual([]);
    const dialog = within(await screen.findByRole("dialog"));
    await click(dialog.getByRole("button", { name: /actions\.restore/ }));
    expect(posts()).toEqual([{ method: "POST", path: "/restore", body: { ids: [2] } }]);
  });
});

describe("挑原档", () => {
  it("移到未转码文件夹: 已经在里面的与不是取回的不算", async () => {
    status = { ...IDLE, source_folder: "/未转码" };
    originals.items = [
      original("ABC-001", {}),
      original("ABC-002", { path: "/未转码/来源/ABC-002/ABC-002.mp4" }),
      original("ABC-003", { fetched: false }),
    ];
    open(<TranscodeOriginalsTab />);
    await rowOf("ABC-001.mp4");
    await click(screen.getByRole("checkbox", { name: /table\.selectPage/ }));
    await click(screen.getByRole("button", { name: /originals\.move/ }));
    expect(posts()).toEqual([]);
    await click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: /originals\.move/ }),
    );
    expect(posts()).toEqual([
      { method: "POST", path: "/originals/move", body: { paths: ["/取回/ABC-001.mp4"] } },
    ]);
  });

  it("转码过的与排着的不能选; 改过的番号一起提交", async () => {
    originals.items = [
      original("ABC-001", { number: null }),
      original("ABC-002", { transcoded: true }),
      original("ABC-003", { status: "pending" }),
      original("ABC-004", { status: "done" }),
    ];
    open(<TranscodeOriginalsTab />, "/page?show=all");
    const row = await rowOf("ABC-001.mp4");
    for (const name of ["ABC-002.mp4", "ABC-003.mp4"]) {
      expect((await rowOf(name)).getByRole("checkbox")).toHaveProperty("disabled", true);
    }
    fireEvent.change(row.getByRole("textbox"), { target: { value: " ABC-111 " } });
    await click(screen.getByRole("checkbox", { name: /table\.selectPage/ }));
    await click(screen.getByRole("button", { name: /originals\.add/ }));
    expect(posts()).toEqual([
      {
        method: "POST",
        path: "",
        body: {
          files: [{ path: "/取回/ABC-001.mp4", number: "ABC-111" }, { path: "/取回/ABC-004.mp4" }],
        },
      },
    ]);
  });

  it.each([
    ["没设取回的文件夹", [], [], /originals\.noFolder/],
    ["文件夹是空的", ["/取回"], [], /originals\.empty/],
    ["都转过了", ["/取回"], [original("ABC-001", { status: "done" })], /originals\.noFresh/],
  ])("%s", async (_name, folders, items, message) => {
    originals = { folders, items };
    open(<TranscodeOriginalsTab />);
    expect(await screen.findByText(message)).toBeTruthy();
  });

  it("换筛选后勾选作废, 看不见的不会一起排上", async () => {
    originals.items = [original("ABC-001", {}), original("ABC-002", { status: "done" })];
    open(<TranscodeOriginalsTab />, "/page?show=all");
    await click((await rowOf("ABC-002.mp4")).getByRole("checkbox"));
    const add = () => screen.getByRole("button", { name: /originals\.add/ });
    expect(add()).toHaveProperty("disabled", false);
    await click(screen.getByRole("radio", { name: /originals\.show\.fresh/ }));
    await waitFor(() => expect(add()).toHaveProperty("disabled", true));
  });

  it.each([
    [1, "blue"],
    [0, "yellow"],
  ])("排上 %i 件时提示是 %s", async (changed, color) => {
    const shown = vi.spyOn(notifications, "show");
    jobs = [job(1, { status: "problem", can_retry: true })];
    replies = { "/retry": { changed } };
    open(<TranscodeQueueTab />);
    await click((await rowOf("ABC-001")).getByRole("button", { name: /actions\.retry/ }));
    await waitFor(() => expect(shown).toHaveBeenCalledWith(expect.objectContaining({ color })));
    shown.mockRestore();
  });

  it("没选输出文件夹时不能排队", async () => {
    status = { ...IDLE, output_folder: "" };
    originals.items = [original("ABC-001", {})];
    open(<TranscodeOriginalsTab />);
    await click((await rowOf("ABC-001.mp4")).getByRole("checkbox"));
    await waitFor(() => expect(screen.getByText(/folder\.output_folder\.unset/)).toBeTruthy());
    expect(screen.getByRole("button", { name: /originals\.add/ })).toHaveProperty("disabled", true);
    cleanup();
  });
});
