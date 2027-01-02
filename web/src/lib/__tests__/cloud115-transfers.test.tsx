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
  DownloadItem,
} from "@/client/types.gen";
import { DiscardCloudActions } from "@/components/cloud115/discard-cloud";
import { canHandOver, DownloadCloud, HandOverButton } from "@/components/cloud115/download-cloud";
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
  cloud_folder: "/云下载/Amane",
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
  can_change_post: false,
  can_accept: false,
  can_replace_old: false,
  old_tasks: [],
  old_tasks_token: "",
  can_fetch: false,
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
let output: string;
let left: Cloud115LeftBehind;
let cloudLeft: Cloud115LeftBehind;

beforeEach(() => {
  sent.length = 0;
  status = IDLE;
  output = "/转好的";
  jobs = [];
  copies = { number: "ABC-001", options: [] };
  left = { folder: "", films: 0, size: 0, places: [] };
  cloudLeft = left;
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
        "/api/transcode/status": { phase: "idle", counts: {}, output_folder: output },
        "": { items: jobs, total: jobs.length },
        "/copies": copies,
        "/left-behind": left,
        "/cloud-left-behind": cloudLeft,
        "/cloud": { queued: 1, skipped: [{ number: "ABC-002", reason: "no_links" }] },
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
    // 挪文件: 先问
    expect(posts()).toEqual([]);
    await click(await dialogButton(/fetchFolder\.move/));
    await waitFor(() => expect(posts()[0]?.path).toBe("/relocate"));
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

  it.each([
    ["勾上就转", "/转好的", {}, true],
    ["没选转好的放在哪时不能勾", "", {}, false],
    ["转码过的那一份不能勾", "/转好的", { transcoded: true }, false],
  ])("取回以后转码: %s", async (_name, folder, changes, allowed) => {
    output = folder;
    copies = { ...copies, options: [copy("a", changes)] };
    await open(<FetchButton number="ABC-001" />);
    await click(await button(/fetch\.action/));
    await screen.findByText(folder === "" ? /transcodeOff/ : /transcodeHint/);
    const box = screen.getByRole("checkbox", { name: /fetch\.transcode/ });
    await waitFor(() => expect(box.matches(":disabled")).toBe(!allowed));
    await click(box);
    await click(await dialogButton(/fetch\.action/));
    await waitFor(() =>
      expect(posts()).toEqual([
        {
          method: "POST",
          path: "/fetch",
          body: { number: "ABC-001", ids: ["a"], transcode: allowed },
        },
      ]),
    );
  });

  it.each<[string, Partial<Cloud115Copies>, Partial<Cloud115JobsStatus>, RegExp]>([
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

describe("云下载", () => {
  const cloud = (changes: Partial<Cloud115JobItem>) =>
    job(1, { kind: "cloud", post: "ABC-001 4K", ...changes });
  const film = (changes: Partial<DownloadItem>): DownloadItem => ({
    number: "ABC-001",
    status: "active",
    kind: "download",
    state: "has_links",
    jl_state: "none",
    source: "list",
    search_mode: "listed",
    ...changes,
  });

  it.each<[string, Partial<Cloud115JobItem>, RegExp, string, boolean]>([
    ["番号对不上可以照样要", { can_accept: true }, /cloudDownload\.accept/, "/1/accept", true],
    ["可以换一个帖子", { can_change_post: true }, /anotherPost/, "/1/another-post", true],
    ["下好的可以取回", { can_fetch: true }, /fetch\.action/, "/1/fetch", false],
  ])("传输页: %s", async (_name, changes, label, path, asks) => {
    jobs = [cloud(changes)];
    await open(<Cloud115TransfersTab />);
    await screen.findByText("ABC-001 4K");
    expect(
      screen.queryAllByRole("button", { name: /accept|anotherPost|fetch\.action/ }),
    ).toHaveLength(1);
    await click(await button(label));
    if (asks) {
      // 接着改 115 账号的两样先问
      expect(posts()).toEqual([]);
      await click(await dialogButton(label));
    }
    await waitFor(() => expect(posts()).toMatchObject([{ path }]));
  });

  it("传输页: 撤掉挡路的旧任务要先确认", async () => {
    jobs = [
      cloud({ can_replace_old: true, old_tasks: ["旧任务甲", "旧任务乙"], old_tasks_token: "t1" }),
    ];
    await open(<Cloud115TransfersTab />);
    await screen.findByText("ABC-001 4K");

    await click(await button(/cloudDownload\.replaceOld/));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/replaceOldConfirm/)).toBeTruthy();
    expect(posts()).toEqual([]);

    await click(dialog.getByRole("button", { name: /cloudDownload\.replaceOld/ }));
    await waitFor(() =>
      expect(posts()).toMatchObject([{ path: "/1/replace-old-task", body: { token: "t1" } }]),
    );
  });

  it("传输页: 115 正在下的不当成出了问题", async () => {
    jobs = [cloud({ status: "waiting", problem: "cloud_running", detail: "40%" })];
    await open(<Cloud115TransfersTab />);
    await screen.findByText(/cloudDownload\.stage\.running/);
    expect(screen.getByText("40%")).toBeTruthy();
    expect(screen.queryByText(/transfers\.problem|transfers\.status\.waiting \(/)).toBeNull();
  });

  it.each<[string, Partial<DownloadItem>, RegExp | null]>([
    ["没交过的能交", {}, /cloudDownload\.action/],
    ["还没有链接的不能交", { state: "pending" }, null],
    ["已取消的请求不能交", { status: "canceled", state: null }, null],
    ["115 上已有的直接取回", { on_cloud115: true }, /fetch\.action/],
    ["在下的显示进度", { transfer: cloud({ status: "waiting", percent: 40.7 }) }, null],
    ["下好的可以取回", { transfer: cloud({ can_fetch: true }) }, /fetch\.action/],
  ])("下载列表: %s", async (_name, changes, label) => {
    const item = film(changes);
    await open(<DownloadCloud item={item} />);
    expect(canHandOver(item)).toBe(Object.keys(changes).length === 0);
    if (label === null) expect(screen.queryByRole("button")).toBeNull();
    else await button(label);
    if (item.transfer?.percent != null) await screen.findByText(/stage\.running.* 40%/);
  });

  it.each<[Partial<Cloud115JobItem>, RegExp]>([
    [{ status: "pending" }, /stage\.running/],
    [{ status: "problem", problem: "links_failed" }, /stage\.problem/],
    [{ status: "done" }, /stage\.stored/],
    [{ status: "working", kind: "fetch" }, /stage\.fetching/],
    [{ status: "problem", kind: "fetch" }, /stage\.problem/],
    [{ status: "done", kind: "fetch" }, /stage\.fetched/],
  ])("下载列表的状态: %o", async (changes, said) => {
    await open(<DownloadCloud item={film({ transfer: cloud(changes) })} />);
    await screen.findByText(said);
  });

  it("成批交之前先问; 没交成的说明原因", async () => {
    await open(<HandOverButton numbers={["ABC-001", "ABC-002"]} />);
    await click(await button(/cloudDownload\.all/));
    expect(posts()).toHaveLength(0);
    await click(await dialogButton(/cloudDownload\.action/));
    await waitFor(() =>
      expect(posts()).toMatchObject([
        { path: "/cloud", body: { numbers: ["ABC-001", "ABC-002"] } },
      ]),
    );
  });

  it.each([true, false])("换位置时问要不要一起搬 (%s)", async (together) => {
    cloudLeft = { folder: "/新的", films: 2, size: 10, places: ["/云下载/Amane"] };
    await open(<Cloud115TransfersTab />);
    const change = await screen.findAllByRole("button", { name: /fetchFolder\.change/ });
    await click(change[1]);
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(dialog.getByRole("textbox"), { target: { value: "/新的" } });
    const box = await dialog.findByRole("checkbox");
    if (!together) await click(box);
    await waitFor(() =>
      expect(dialog.getByRole("button", { name: /save|submit|confirm/i })).toHaveProperty(
        "disabled",
        false,
      ),
    );
    await click(dialog.getByRole("button", { name: /save|submit|confirm/i }));
    await waitFor(() =>
      expect(posts().map((call) => call.path)).toEqual(
        together ? ["/api/config", "/cloud-move"] : ["/api/config"],
      ),
    );
    expect(posts()[0].body).toEqual({ cloud115: { cloud_folder: "/新的" } });
  });
});

describe("改动 115 的单部与搬动按钮先问", () => {
  const idle = {
    transfer: null,
    on_cloud115: false,
    status: "active",
    state: "has_links",
  } as const;

  it.each<[string, () => ReactElement, RegExp, string]>([
    [
      "单部上传",
      () => <DiscardCloudActions metadataId={1} onRestoring={() => {}} unsent away={false} />,
      /discard\.upload/,
      "/upload",
    ],
    [
      "单部云下载",
      () => <DownloadCloud item={{ number: "ABC-001", ...idle } as unknown as DownloadItem} />,
      /cloudDownload\.action/,
      "/cloud",
    ],
  ])("%s", async (_name, element, name, path) => {
    await open(element());
    await click(await button(name));
    expect(posts()).toHaveLength(0);
    await click(await dialogButton(name));
    await waitFor(() => expect(posts().map((call) => call.path)).toEqual([path]));
  });

  it("在 115 上搬动", async () => {
    cloudLeft = { folder: "/新的", films: 2, size: 10, places: ["/旧"] };
    await open(<Cloud115TransfersTab />);
    await click(await button(/fetchFolder\.move/));
    expect(posts()).toHaveLength(0);
    await click(await dialogButton(/fetchFolder\.move/));
    await waitFor(() => expect(posts().map((call) => call.path)).toEqual(["/cloud-move"]));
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
