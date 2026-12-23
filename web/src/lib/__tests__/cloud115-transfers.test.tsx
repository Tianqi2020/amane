import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type {
  Cloud115Copies,
  Cloud115Copy,
  Cloud115JobItem,
  Cloud115JobsStatus,
  Cloud115LeftBehind,
} from "@/client/types.gen";
import { DiscardCloudActions } from "@/components/cloud115/discard-cloud";
import { FetchButton } from "@/components/cloud115/fetch-modal";
import { Cloud115TransfersTab } from "@/components/cloud115/transfers-tab";
import { ConfirmHost } from "@/lib/confirm";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};

const IDLE: Cloud115JobsStatus = {
  phase: "idle",
  counts: { problem: 1, done: 1 },
  download_rate: 0,
  upload_rate: 0,
  unsent_films: 0,
  unsent_size: 0,
  upload_discards: false,
  fetch_folder: "/取回",
};

const job = (id: number, changes: Partial<Cloud115JobItem>): Cloud115JobItem => ({
  id,
  kind: "upload",
  status: "done",
  number: `ABC-00${id}`,
  size: 1000,
  places: [],
  created_at: "2026-12-22T00:00:00Z",
  updated_at: "2026-12-22T00:00:00Z",
  can_retry: false,
  can_cancel: false,
  ...changes,
});

const copy = (id: string, changes: Partial<Cloud115Copy>): Cloud115Copy => ({
  ids: [id],
  folder: `/片/${id}`,
  names: [`${id}.rar`],
  folder_url: "https://115.com/",
  transcoded: false,
  verified: false,
  checked: false,
  packing: "rar",
  encrypted: false,
  size: 1000,
  cds: [],
  missing: false,
  ...changes,
});

const sent: { method: string; path: string; body: unknown }[] = [];
let status: Cloud115JobsStatus;
let jobs: Cloud115JobItem[];
let copies: Cloud115Copies;
let left: Cloud115LeftBehind;

beforeEach(() => {
  sent.length = 0;
  status = IDLE;
  jobs = [];
  copies = { number: "ABC-001", options: [], held: false };
  left = { folder: "", films: 0, size: 0, places: [] };
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const url = new URL(request.url);
      const text = request.method === "GET" ? "" : await request.text();
      const path = url.pathname.replace("/api/cloud115/jobs", "");
      sent.push({ method: request.method, path, body: text === "" ? null : JSON.parse(text) });
      const bodies: Record<string, unknown> = {
        "/status": status,
        "": { items: jobs, total: jobs.length },
        "/copies": copies,
        "/left-behind": left,
        "/fetch": job(9, { kind: "fetch", status: "pending" }),
      };
      return new Response(JSON.stringify(bodies[path] ?? { changed: 1 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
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
const posts = () => sent.filter((call) => call.method !== "GET");
const click = async (element: HTMLElement) => {
  await act(async () => {
    fireEvent.click(element);
  });
};
const button = (name: RegExp) => screen.findByRole("button", { name });
/** 弹窗里的按钮; 页面上可能有同名的. */
const dialogButton = async (name: RegExp) =>
  within(await screen.findByRole("dialog")).findByRole("button", { name });

describe("「传输」页", () => {
  it("批量按钮只对用得上的生效; 停下的原因写在行里", async () => {
    jobs = [
      job(1, { status: "problem", problem: "no_space", detail: "满了", can_retry: true }),
      job(2, { status: "working", moved: 5000, upload_rate: 10, can_cancel: true }),
      job(3, {}),
    ];
    await open(<Cloud115TransfersTab />);
    await screen.findByText(/transfers\.problem\.no_space/);
    expect(screen.getByText("满了")).toBeTruthy();
    // 重传过的不显示成超过总数
    expect(screen.getByText(/transfers\.moved.*repack\.rate/)).toBeTruthy();

    await click(await screen.findByRole("checkbox", { name: /selectPage/ }));
    await click((await screen.findAllByRole("button", { name: /^repack\.retry$/ }))[0]);
    await click((await screen.findAllByRole("button", { name: /^transfers\.cancel$/ }))[0]);
    expect(posts().map((call) => [call.path, call.body])).toEqual([
      ["/retry", { ids: [1] }],
      ["/cancel", { ids: [2] }],
    ]);
  });

  it("上传前先问; 没有要传的不能点", async () => {
    await open(<Cloud115TransfersTab />);
    expect(await button(/^transfers\.upload$/)).toHaveProperty("disabled", true);

    cleanup();
    status = { ...IDLE, unsent_films: 2, unsent_size: 10 };
    await open(<Cloud115TransfersTab />);
    await click(await button(/^transfers\.upload$/));
    expect(posts()).toEqual([]);
    await click(await dialogButton(/^transfers\.upload$/));
    await waitFor(() => expect(posts()[0]).toMatchObject({ path: "/upload", body: {} }));
  });

  it("自己停下的写明原因, 点继续", async () => {
    status = { ...IDLE, phase: "paused", stopped: "login_lost", error: "要重新登录" };
    await open(<Cloud115TransfersTab />);
    await screen.findByText(/repack\.stopped\.login_lost.*要重新登录/);
    await click(await button(/repack\.resume/));
    expect(posts()[0]?.path).toBe("/resume");
  });

  it("换了文件夹还有留在原处的, 可以移过去", async () => {
    left = { folder: "/取回", films: 2, size: 10, places: ["/旧"] };
    await open(<Cloud115TransfersTab />);
    await click(await button(/fetchFolder\.move/));
    expect(posts()[0]?.path).toBe("/relocate");
  });
});

describe("「取回本机」", () => {
  it("缺分卷的不能选, 默认第一份能取的; 分集一起取", async () => {
    copies = {
      ...copies,
      options: [
        copy("a", { missing: true }),
        copy("b", { ids: ["b1", "b2"], cds: [1, 2] }),
        copy("c", {}),
      ],
    };
    await open(<FetchButton number="ABC-001" />);
    await click(await button(/fetch\.action/));
    const radios = await screen.findAllByRole("radio");
    expect(radios.map((radio) => [radio.matches(":disabled"), radio.matches(":checked")])).toEqual([
      [true, false],
      [false, true],
      [false, false],
    ]);
    const submit = await dialogButton(/fetch\.action/);
    await waitFor(() => expect(submit).toHaveProperty("disabled", false));
    await click(submit);
    await waitFor(() =>
      expect(posts()[0]).toMatchObject({
        path: "/fetch",
        body: { number: "ABC-001", ids: ["b1", "b2"] },
      }),
    );
  });

  it.each<[string, Partial<Cloud115Copies>, Partial<Cloud115JobsStatus>, RegExp]>([
    ["暂停处理", { held: true }, {}, /fetch\.held/],
    [
      "已经在取回",
      { fetching: job(1, { kind: "fetch", status: "working" }) },
      {},
      /fetch\.already/,
    ],
    ["没设文件夹", {}, { fetch_folder: "" }, /fetchFolder\.unset/],
  ])("%s时说明原因, 不能提交", async (_name, changes, state, said) => {
    copies = { ...copies, options: [copy("a", {})], ...changes };
    status = { ...IDLE, ...state };
    await open(<FetchButton number="ABC-001" />);
    await click(await button(/fetch\.action/));
    await screen.findByText(said);
    expect(await dialogButton(/fetch\.action/)).toHaveProperty("disabled", true);
  });
});

describe("弃置片与 115", () => {
  const panel = (props: { unsent: boolean; away: boolean }) => (
    <DiscardCloudActions metadataId={1} onRestoring={() => {}} {...props} />
  );

  it("包只在 115 上: 问过再取回", async () => {
    await open(panel({ unsent: false, away: true }));
    await click(await button(/discard\.fetch/));
    await click(await dialogButton(/discard\.fetch/));
    await waitFor(() =>
      expect(posts()[0]).toMatchObject({ path: "/undiscard", body: { metadata_ids: [1] } }),
    );
  });

  it("正在传时不能重复提交, 显示做到哪", async () => {
    jobs = [job(1, { status: "working" }), job(2, { kind: "fetch", status: "working" })];
    await open(panel({ unsent: true, away: false }));
    await screen.findByText(/transfers\.kind\.upload/);
    expect(screen.queryByText(/transfers\.kind\.fetch/)).toBeNull();
    expect(await button(/discard\.upload/)).toHaveProperty("disabled", true);
  });
});
