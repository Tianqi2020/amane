import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import type { Cloud115Sources, Cloud115Status } from "@/client/types.gen";
import { crumbs, replaceRule } from "@/components/cloud115/folder-rules";
import { Cloud115SourcesTab } from "@/components/cloud115/sources-tab";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
// jsdom 没有实现, 列表换页时会调.
Element.prototype.scrollTo ??= () => {};

describe("文件夹规则", () => {
  const rules = [{ path: "/片/甲", version: "DMM", transcoded: false }];

  it.each([
    ["换掉同一文件夹的", { path: "/片/甲", version: "R18", transcoded: true }, ["/片/甲:R18:true"]],
    [
      "新的按路径排",
      { path: "/片", version: "", transcoded: true },
      ["/片::true", "/片/甲:DMM:false"],
    ],
    ["什么都没定的去掉", { path: "/片/甲", version: "", transcoded: false }, []],
    ["没有规则时去掉不出错", { path: "/别处", version: "" }, ["/片/甲:DMM:false"]],
  ])("%s", (_name, rule, expected) => {
    expect(replaceRule(rules, rule).map((r) => `${r.path}:${r.version}:${r.transcoded}`)).toEqual(
      expected,
    );
  });

  it("面包屑从选中的文件夹算起", () => {
    expect(crumbs("/片/库/甲/乙", ["/片/库", "/片/库2"])).toEqual([
      { path: "/片/库", name: "/片/库" },
      { path: "/片/库/甲", name: "甲" },
      { path: "/片/库/甲/乙", name: "乙" },
    ]);
    expect(crumbs("/片/库", ["/片/库"])).toEqual([{ path: "/片/库", name: "/片/库" }]);
    expect(crumbs("/别处/甲", ["/片"]).map((crumb) => crumb.path)).toEqual(["/别处", "/别处/甲"]);
  });
});

const STATUS: Cloud115Status = {
  login: { user_id: "1", app: "tv", logged_in_at: "2026-12-22T00:00:00Z" },
  login_app: "tv",
  password_saved: true,
  archive_root: "Amane",
  include_paths: ["/片"],
  exclude_paths: [],
  trusted_paths: ["/片"],
  unlisted_paths: [],
  scan: {
    id: 1,
    started_at: "2026-12-22T00:00:00Z",
    finished_at: "2026-12-22T01:00:00Z",
    dirs_listed: 2,
    entries_seen: 3,
  },
  scanning: false,
  applying: false,
  categories: {},
  videos_recognized: 0,
  videos_unrecognized: 0,
  videos_in_library: 0,
  library_films_with_original: 0,
};

const SOURCES: Cloud115Sources = {
  ready: true,
  choices: [
    { name: "DMM", folder: "DMM-原版" },
    { name: "R18", folder: "R18-原版" },
  ],
  folders: [
    { path: "/片", name: "片", files: 1, versions: {}, undecided: 1, expandable: false },
    {
      path: "/片/甲",
      name: "甲",
      files: 3,
      versions: { "DMM-原版": 2 },
      undecided: 1,
      expandable: true,
      rule: { path: "/片/甲", version: "DMM", transcoded: false },
    },
  ],
  total: 2,
  undecided: 2,
  rules: [
    { path: "/片/甲", version: "DMM", transcoded: false },
    { path: "/片/看不见的", version: "R18", transcoded: false },
  ],
};

const open = () =>
  renderAt(
    "/page?folder=%2F片",
    <QueryClientProvider client={new QueryClient()}>
      <Cloud115SourcesTab />
    </QueryClientProvider>,
  );

describe("「来源」页", () => {
  const sent: { method: string; url: string; body: unknown }[] = [];

  beforeEach(() => {
    sent.length = 0;
    apiClient.setConfig({
      baseUrl: "http://localhost",
      fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new Request(input, init);
        const url = new URL(request.url);
        const text = request.method === "GET" ? "" : await request.text();
        sent.push({
          method: request.method,
          url: url.pathname + url.search,
          body: text === "" ? null : JSON.parse(text),
        });
        const body = url.pathname.endsWith("/sources") ? SOURCES : STATUS;
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      },
    });
  });

  it("改一处时连同没列出来的规则整张表一起存; 直接放在这一级的不能单独定", async () => {
    await open();
    const transcoded = await screen.findByRole("checkbox", { name: /transcodedOf/ });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);
    await act(async () => {
      fireEvent.click(transcoded);
    });
    await waitFor(() => expect(sent.some((call) => call.method === "PATCH")).toBe(true));
    expect(sent.find((call) => call.method === "PATCH")?.body).toEqual({
      cloud115: {
        folder_rules: [
          { path: "/片/甲", version: "DMM", transcoded: true },
          { path: "/片/看不见的", version: "R18", transcoded: false },
        ],
      },
    });
  });

  it("点文件夹进下一级, 按那一级重新取", async () => {
    await open();
    fireEvent.click(await screen.findByRole("button", { name: "甲" }));
    await waitFor(() =>
      expect(sent.some((call) => decodeURIComponent(call.url).includes("parent=/片/甲"))).toBe(
        true,
      ),
    );
  });
});
