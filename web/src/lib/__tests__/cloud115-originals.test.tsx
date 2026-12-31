import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type {
  Cloud115KeyHoldItem,
  Cloud115OriginalItem,
  Cloud115RepackStatus,
  Cloud115TransferCheck,
} from "@/client/types.gen";
import { videoFacts } from "@/components/cloud115/original-details";
import { ConfirmHost } from "@/lib/confirm";
import { Cloud115OriginalsTab } from "@/components/cloud115/originals-tab";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
// jsdom 没有实现, 列表换页时会调.
Element.prototype.scrollTo ??= () => {};

describe("视频信息", () => {
  it.each([
    [
      { duration_s: 7293, width: 1920, height: 1080, frame_rate: 59.94, codec: "h264" },
      "2:01:33 · H264 · 1920x1080 · 59.94 fps",
    ],
    [{ duration_s: null, width: 1920, height: null, codec: "hevc" }, "H265"],
    [{}, ""],
  ])("%j", (file, expected) => expect(videoFacts(file)).toBe(expected));
});

const IDLE: Cloud115RepackStatus = {
  running: false,
  phase: "off",
  download_rate: 0,
  upload_rate: 0,
  uploaded_24h: 0,
  daily_limit: 0,
  counts: { pending: 1, problem: 2, verified: 1 },
  sizes: { pending: 1000 },
  problems: { duration_mismatch: 1, no_number: 1 },
};

const row = (id: number, changes: Partial<Cloud115OriginalItem>): Cloud115OriginalItem => ({
  id,
  number: `ABC-00${id}`,
  number_picked: false,
  version: "DMM-原版",
  packing: "rar",
  status: "pending",
  step: "new",
  folder: "/片/甲",
  path: `/片/甲/${id}.rar`,
  size: 1000,
  volumes: 1,
  updated_at: "2026-12-22T00:00:00Z",
  can_accept: false,
  can_undo: false,
  ...changes,
});

const ROWS = [
  row(1, {}),
  row(2, { status: "problem", problem: "duration_mismatch", can_accept: true }),
  row(3, { status: "problem", problem: "no_number", number: null }),
  row(4, { status: "verified", step: "swapped", can_undo: true, pack_sha1: "F".repeat(40) }),
];

describe("「原版核实」页", () => {
  const sent: { method: string; path: string; body: unknown }[] = [];
  let status: Cloud115RepackStatus = IDLE;
  let held: Cloud115KeyHoldItem[] = [];

  beforeEach(() => {
    sent.length = 0;
    status = IDLE;
    held = [];
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        const url = new URL(request.url);
        const text = request.method === "GET" ? "" : await request.text();
        sent.push({
          method: request.method,
          path: url.pathname.replace("/api/cloud115/repack", "") + url.search,
          body: text === "" ? null : JSON.parse(text),
        });
        const body = url.pathname.endsWith("/status")
          ? status
          : url.pathname.endsWith("/holds")
            ? { items: held }
            : url.pathname.endsWith("/originals")
              ? { items: ROWS, total: ROWS.length }
              : { changed: 1 };
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      },
    });
  });

  const open = (address = "/page") =>
    renderAt(
      address,
      <QueryClientProvider client={new QueryClient()}>
        <ConfirmHost />
        <Cloud115OriginalsTab />
      </QueryClientProvider>,
    );
  const posts = () => sent.filter((call) => call.method !== "GET");
  const click = async (element: HTMLElement) => {
    await act(async () => {
      fireEvent.click(element);
    });
  };
  const button = (name: RegExp) => screen.findByRole("button", { name });

  it("没开始时可以先做几份; 缺条件时开始不了并写明缺什么", async () => {
    await open();
    await click(await button(/repack\.trial/));
    expect(posts()).toEqual([]); // 开跑会改 115: 先问
    await click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: /repack\.trial/ }),
    );
    expect(posts()).toEqual([{ method: "POST", path: "/start", body: { trial: 3 } }]);

    status = { ...IDLE, blocker: { reason: "no_password", text: "没有设置密码" } };
    await open();
    await screen.findByText(/repack\.blocked/);
    for (const name of [/repack\.trial/, /repack\.resume/]) {
      const found = screen.getAllByRole("button", { name }).at(-1);
      expect(found).toHaveProperty("disabled", true);
    }
  });

  it("钥匙没导出而留着的旧文件列出来, 在确认框里点了才提交", async () => {
    held = ["a", "b"].map((id) => ({
      file_id: id,
      number: "ABC-001",
      name: `${id}.rar`,
      path: `/片/甲/${id}.rar`,
      size: 1000,
      key_id: "key-1",
      held_at: "2026-12-30T00:00:00Z",
      background: true,
    }));
    await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <ConfirmHost />
        <Cloud115OriginalsTab />
      </QueryClientProvider>,
    );
    const card = await screen.findByTestId("cloud115-key-holds");
    await click(within(card).getAllByRole("button", { name: /repack\.holds\.confirmOne/ })[1]!);
    expect(posts()).toEqual([]);
    const dialog = await screen.findByRole("dialog");
    await click(within(dialog).getByRole("button", { name: /repack\.holds\.confirm$/ }));
    await waitFor(() =>
      expect(posts()).toEqual([
        {
          method: "POST",
          path: "/holds/confirm",
          body: { holds: [{ file_id: "b", key_id: "key-1" }] },
        },
      ]),
    );
  });

  it("在跑时只能暂停或中止", async () => {
    status = { ...IDLE, running: true, phase: "working", trial_left: 2 };
    await open();
    expect((await screen.findByTestId("cloud115-repack-line")).textContent).toMatch(
      /phase\.working.*trialLeft.*down.*up.*left/,
    );
    expect(screen.queryByRole("button", { name: /repack\.(start|resume|trial)/ })).toBeNull();
    await click(await button(/repack\.pause/));
    expect(posts()[0]?.path).toBe("/pause");
  });

  it("批量按钮只对用得上的几份生效", async () => {
    await open();
    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    await click(await button(/^repack\.retry$/));
    await click(await button(/^repack\.accept$/));
    await click(await button(/^repack\.ignore$/));
    expect(posts().map((call) => [call.path, call.body])).toEqual([
      ["/originals/retry", { ids: [2, 3] }],
      ["/originals/retry", { ids: [2], accept: true }],
      ["/originals/ignore", { ids: [1, 2, 3] }],
    ]);
  });

  it("换筛选后勾选清掉", async () => {
    const { history } = await open();
    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    await act(async () => {
      history.push("/page?status=problem");
    });
    await waitFor(() =>
      expect(sent.some((call) => call.path.includes("status=problem"))).toBe(true),
    );
    const boxes = await screen.findAllByRole<HTMLInputElement>("checkbox");
    expect(boxes.some((box) => box.checked)).toBe(false);
  });

  it.each([
    ["ABC-001", ["ignore"]],
    ["ABC-002", ["retry", "accept", "ignore"]],
    ["ABC-004", ["undo"]],
  ])("%s 的菜单只列用得上的", async (number, expected) => {
    await open();
    const line = (await screen.findByText(number)).closest("tr") as HTMLElement;
    await click(within(line).getByRole("button", { name: /repack\.more/ }));
    const items = await screen.findAllByRole("menuitem", { hidden: true });
    expect(items.map((item) => item.textContent)).toEqual(expected.map((key) => `repack.${key}`));
  });

  it("认不出番号的填好就提交", async () => {
    await open();
    const line = (await screen.findByText("repack.noNumber")).closest("tr") as HTMLElement;
    await click(within(line).getByRole("button", { name: /repack\.more/ }));
    await click(await screen.findByRole("menuitem", { name: /setNumber/, hidden: true }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: " ABC-009 " } });
    await click(within(dialog).getByRole("button", { name: /save|保存/i }));
    await waitFor(() =>
      expect(posts()).toEqual([
        { method: "PUT", path: "/originals/3/number", body: { number: "ABC-009" } },
      ]),
    );
  });

  it("试传的每一步都列出来, 有一步失败就说没有全部通过", async () => {
    const check: Cloud115TransferCheck = {
      running: false,
      started_at: "2026-12-22T00:00:00Z",
      steps: [
        { name: "上传", ok: true, detail: "9 MB/s" },
        { name: "下载", ok: false, detail: "内容不一致" },
      ],
    };
    status = { ...IDLE, check };
    await open();
    const box = await screen.findByTestId("cloud115-transfer-check");
    expect(box.textContent).toMatch(/checkFailed.*上传: 9 MB\/s.*下载: 内容不一致/);
  });
});
