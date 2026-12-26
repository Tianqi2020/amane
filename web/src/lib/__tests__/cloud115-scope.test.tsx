import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { Cloud115ScanInfo, Cloud115Status } from "@/client/types.gen";
import { Cloud115OverviewTab } from "@/components/cloud115/overview-tab";
import {
  isIncluded,
  sameSelection,
  setIncluded,
  setTrusted,
} from "@/components/cloud115/scope-selection";
import { renderAt } from "./route-harness";

// jsdom 没有 ResizeObserver, 概况里表格的横向滚动容器要用.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};

describe("整理范围的勾选", () => {
  const empty = { include: [], exclude: [], trusted: [] };

  it("勾上级并掉下级; 名字只是前缀相同的不算下级", () => {
    const both = setIncluded(setIncluded(empty, "/影片/新", true), "/影片2", true);
    expect(both.include).toEqual(["/影片/新", "/影片2"]);
    // 只勾了子文件夹时, 同级别的文件夹不包含
    expect(isIncluded(both, "/影片/别的")).toBe(false);
    const parent = setIncluded(both, "/影片", true);
    expect(parent.include).toEqual(["/影片", "/影片2"]);
    // 已由上级带上的再勾一次不重复
    expect(setIncluded(parent, "/影片/新", true).include).toEqual(parent.include);
  });

  it("勾了上级再去掉其中一个: 记为跳过, 可信也去掉; 重新勾上级就全都要", () => {
    const parent = setTrusted(setIncluded(empty, "/影片", true), "/影片/新", true);
    const without = setIncluded(parent, "/影片/新", false);
    expect(without).toEqual({ include: ["/影片"], exclude: ["/影片/新"], trusted: [] });
    expect([isIncluded(without, "/影片/新/a"), isIncluded(without, "/影片/旧")]).toEqual([
      false,
      true,
    ]);
    expect(setTrusted(without, "/影片/新", true)).toEqual(without);
    expect(setIncluded(without, "/影片/新", true).exclude).toEqual([]);
    expect(setIncluded(without, "/影片", true).exclude).toEqual([]);
    // 去掉上级时, 里面的跳过一起清掉, 别处的不动
    expect(setIncluded({ ...without, exclude: ["/影片/新", "/其它"] }, "/影片", false)).toEqual({
      ...empty,
      exclude: ["/其它"],
    });
  });

  it("可信只能标在范围里; 取消范围时一起去掉", () => {
    expect(setTrusted(empty, "/影片", true)).toEqual(empty);
    const chosen = setTrusted(setIncluded(empty, "/影片", true), "/影片/原版", true);
    expect(chosen).toEqual({ include: ["/影片"], exclude: [], trusted: ["/影片/原版"] });
    expect(setTrusted(chosen, "/影片/原版", false).trusted).toEqual([]);
    expect(setIncluded(chosen, "/影片", false)).toEqual(empty);
  });

  it("顺序不同不算改过", () => {
    const ab = { ...empty, include: ["/a", "/b"] };
    expect(sameSelection(ab, { ...empty, include: ["/b", "/a"] })).toBe(true);
    expect(sameSelection(ab, { ...ab, exclude: ["/a/x"] })).toBe(false);
    expect(sameSelection(ab, { ...ab, trusted: ["/a"] })).toBe(false);
  });
});

const SCAN: Cloud115ScanInfo = {
  id: 1,
  started_at: "2026-01-01T00:00:00Z",
  finished_at: null,
  dirs_listed: 3,
  entries_seen: 40,
  stopped: null,
};
const STATUS: Cloud115Status = {
  login: {
    user_id: "9",
    user_name: "tester",
    app: "tv",
    logged_in_at: "2026-01-01T00:00:00Z",
  },
  login_app: "tv",
  password_saved: false,
  scan: null,
  last_finished_scan_at: null,
  scanning: false,
  applying: false,
  include_paths: ["/影片"],
  exclude_paths: [],
  trusted_paths: [],
  unlisted_paths: [],
  archive_root: "Amane",
  categories: {},
  videos_recognized: 0,
  videos_unrecognized: 0,
  videos_in_library: 0,
  library_films_with_original: 0,
};
const FOLDERS: Record<string, { id: string; name: string; path: string }[]> = {
  "0": [
    { id: "1", name: "影片", path: "/影片" },
    { id: "2", name: "游戏", path: "/游戏" },
  ],
  "1": [
    { id: "3", name: "原版", path: "/影片/原版" },
    { id: "4", name: "杂", path: "/影片/杂" },
  ],
};

interface Call {
  path: string;
  body: unknown;
}

/** 状态与文件夹按给定内容应答, 其余成功; 返回改动类请求. */
function serve(status: Cloud115Status): Call[] {
  const calls: Call[] = [];
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: Request | string, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(String(input), init);
      const url = new URL(req.url);
      if (req.method !== "GET") {
        const text = await req.text();
        calls.push({ path: url.pathname, body: text === "" ? null : JSON.parse(text) });
      }
      const reply = url.pathname.endsWith("/status")
        ? status
        : url.pathname.endsWith("/folders")
          ? (FOLDERS[url.searchParams.get("parent_id") ?? "0"] ?? [])
          : {};
      return new Response(JSON.stringify(reply), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as typeof fetch,
  });
  return calls;
}

async function show(status: Partial<Cloud115Status>): Promise<Call[]> {
  const calls = serve({ ...STATUS, ...status });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <Cloud115OverviewTab />
    </QueryClientProvider>,
  );
  await screen.findByTestId("cloud115-scan-line");
  return calls;
}
const button = (text: string) => screen.queryByText(text)?.closest("button") ?? null;
const press = async (text: string) => {
  await act(async () => {
    button(text)?.click();
  });
};

describe("115 概况: 选文件夹与盘点", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("没选文件夹时不能盘点", async () => {
    await show({ include_paths: [] });
    expect(button("scan.start")?.disabled).toBe(true);
    expect(screen.getByText("scan.needScope")).toBeTruthy();
  });

  it.each([
    ["没盘点过", { scan: null }, ["scan.start"], "scan.never"],
    [
      "进行中",
      { scan: SCAN, scanning: true },
      ["scan.pause", "scan.abandon", "scan.restart"],
      "scan.running",
    ],
    [
      "已暂停",
      { scan: { ...SCAN, stopped: "paused" as const } },
      ["scan.resume", "scan.abandon", "scan.restart"],
      "scan.paused",
    ],
    [
      "已中止",
      { scan: { ...SCAN, stopped: "abandoned" as const, finished_at: "2026-01-01T01:00:00Z" } },
      ["scan.start"],
      "scan.abandoned",
    ],
    [
      "做完",
      { scan: { ...SCAN, finished_at: "2026-01-01T01:00:00Z" } },
      ["scan.again"],
      "scan.finished",
    ],
  ])("%s: 只给用得上的按钮", async (_name, status, expected, line) => {
    await show(status);
    const all = ["start", "resume", "again", "pause", "abandon", "restart"].map((k) => `scan.${k}`);
    expect(all.filter((key) => button(key) !== null).toSorted()).toEqual(expected.toSorted());
    expect(screen.getByTestId("cloud115-scan-line").textContent).toBe(line);
  });

  it("暂停保留进度", async () => {
    const calls = await show({ scan: SCAN, scanning: true });
    await press("scan.pause");
    await waitFor(() =>
      expect(calls).toEqual([{ path: "/api/cloud115/scan/stop", body: { abandon: false } }]),
    );
  });

  it("选文件夹: 逐层勾选、去掉其中一个、标可信后一起存", async () => {
    const calls = await show({});
    await press("scope.choose");
    fireEvent.click(await screen.findByLabelText("游戏"));
    await act(async () => {
      (await screen.findAllByLabelText("scope.expand"))[0]?.click();
    });
    fireEvent.click(await screen.findByLabelText("杂"));
    // 可信只出现在选中的文件夹后面: 影片、原版、游戏
    const trust = await screen.findAllByLabelText("scope.trust");
    expect(trust).toHaveLength(3);
    fireEvent.click(trust[1] as HTMLElement);
    await press("actions.save");
    await waitFor(() =>
      expect(calls).toEqual([
        {
          path: "/api/config",
          body: {
            cloud115: {
              include_paths: ["/影片", "/游戏"],
              exclude_paths: ["/影片/杂"],
              trusted_paths: ["/影片/原版"],
            },
          },
        },
      ]),
    );
  });
});

describe("115 概况: 登录只在「设置 › 账号与密钥」", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it.each([
    ["没登录", null, "login.notLoggedIn"],
    ["已登录", STATUS.login, "tester"],
  ])("%s: 只显示状态和去设置的链接", async (_name, login, shown) => {
    serve({ ...STATUS, login: login ?? null });
    const { history } = await renderAt(
      "/page",
      <QueryClientProvider client={new QueryClient()}>
        <Cloud115OverviewTab />
      </QueryClientProvider>,
    );
    await screen.findByText(shown);
    for (const text of ["login.byPassword", "login.logout", "login.check"]) {
      expect(screen.queryByText(text)).toBeNull();
    }
    expect(screen.queryByLabelText("login.password")).toBeNull();
    await press(login === null ? "login.toSettings" : "login.manage");
    expect(history.location.pathname).toBe("/settings");
    expect(history.location.search).toContain("section=accounts");
    expect(history.location.search).toContain("block=cloud115Account");
  });
});
