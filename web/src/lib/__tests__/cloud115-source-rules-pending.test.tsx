// (fork) Q466 G10b-14: 来源页改一行就用查询缓存里的整张 folder_rules 提交; 上一笔存完、sources 还没重取完时再改另一行,
// 旧的 rules 会盖掉上一笔. 前提: sources 要按全部文件现算, 重取要一会儿, 这期间控件已经解禁.
// 断言: 第二次提交里仍带着第一次改的那一条 (或者这期间控件是禁用的, 点了不发请求).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";
import { client as apiClient } from "@/client/client.gen";
import { Cloud115SourcesTab } from "@/components/cloud115/sources-tab";
import { renderAt } from "./route-harness";

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollTo ??= () => {};

const row = (name: string) => ({
  path: `/片/${name}`,
  name,
  files: 1,
  versions: {},
  undecided: 1,
  expandable: false,
});
const SOURCES = {
  ready: true,
  choices: [],
  folders: [row("甲"), row("乙")],
  total: 2,
  undecided: 2,
  rules: [],
};
const STATUS = {
  login: null,
  include_paths: ["/片"],
  scan: null,
  scanning: false,
  applying: false,
};

it("keeps the first change when a second row is edited before the list has reloaded", async () => {
  const patches: { cloud115: { folder_rules: { path: string; transcoded: boolean }[] } }[] = [];
  let reads = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      let body: unknown = STATUS;
      if (request.method === "PATCH") {
        patches.push(JSON.parse(await request.text()));
        body = {};
      } else if (path.endsWith("/sources")) {
        reads += 1;
        if (reads > 1) return new Promise<Response>(() => {}); // 重取还没回来
        body = SOURCES;
      }
      return new Response(JSON.stringify(body), {
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <Cloud115SourcesTab />
    </QueryClientProvider>,
  );
  const [first] = await screen.findAllByRole("checkbox", { name: /transcodedOf|甲/ });
  await act(async () => {
    fireEvent.click(first);
  });
  await waitFor(() => expect(reads).toBe(2));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
  const second = screen.getAllByRole("checkbox")[1] as HTMLInputElement;
  const blocked = second.disabled;
  await act(async () => {
    fireEvent.click(second);
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
  if (blocked) return;
  expect(patches).toHaveLength(2);
  expect(patches[1].cloud115.folder_rules.map((rule) => rule.path)).toEqual(["/片/甲", "/片/乙"]);
});

it("Q466: disables every row's controls until the saved list has been read back", async () => {
  let reads = 0;
  apiClient.setConfig({
    baseUrl: "http://localhost",
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      const path = new URL(request.url).pathname;
      let body: unknown = STATUS;
      if (request.method === "PATCH") body = {};
      else if (path.endsWith("/sources")) {
        reads += 1;
        if (reads > 1) return new Promise<Response>(() => {});
        body = SOURCES;
      }
      return new Response(JSON.stringify(body), {
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch,
  });
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <Cloud115SourcesTab />
    </QueryClientProvider>,
  );
  const boxes = (await screen.findAllByRole("checkbox")) as HTMLInputElement[];
  await act(async () => {
    fireEvent.click(boxes[0]);
  });
  await waitFor(() => expect(reads).toBe(2));

  await waitFor(() =>
    expect((screen.getAllByRole("checkbox") as HTMLInputElement[]).map((box) => box.disabled)).toEqual([
      true,
      true,
    ]),
  );
});
