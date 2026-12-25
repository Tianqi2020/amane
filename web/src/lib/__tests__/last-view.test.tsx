import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  redirect,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { z } from "zod";
import {
  filledSearch,
  installLastView,
  recordChange,
  rememberView,
  restoreOnEntry,
  type SearchBag,
  sectionTarget,
  tabView,
} from "@/lib/last-view";
import { NOT_REMEMBERED_PAGES, REMEMBERED_PAGES } from "@/lib/last-view-pages";
import { actorListDefaultsSchema, feedListDefaults } from "@/lib/nav-defaults";
import { routeTree } from "@/routeTree.gen";
import { useUIStore } from "@/stores/ui";

const noDefaults = useUIStore.getState().listDefaults;

beforeEach(() => {
  window.localStorage.clear();
  useUIStore.setState({ listDefaults: noDefaults });
});

window.scrollTo = () => {}; // jsdom 没有实现, 路由换页时会调

afterEach(cleanup);

/** 剥到 zod object 为止 (路由的校验可能套了 transform), 取参数名. */
function paramNames(schema: unknown): string[] {
  if (schema instanceof z.ZodObject) return Object.keys(schema.shape);
  if (schema instanceof z.ZodPipe) return paramNames(schema.in);
  throw new Error("validateSearch 不是 zod object, 测试读不出参数名");
}

describe("登记表与路由一致", () => {
  const router = createRouter({ routeTree, history: createMemoryHistory() });
  const routes = Object.values(router.routesByPath)
    .filter((route) => route.options.validateSearch !== undefined)
    .map((route) => ({
      path: route.fullPath.length > 1 ? route.fullPath.replace(/\/$/, "") : route.fullPath,
      params: paramNames(route.options.validateSearch).toSorted(),
    }));

  it("带地址参数的页面要么记, 要么写明不记", () => {
    const listed = [...Object.keys(REMEMBERED_PAGES), ...NOT_REMEMBERED_PAGES];
    expect(listed.toSorted()).toEqual(routes.map((r) => r.path).toSorted());
  });

  it.each(Object.entries(REMEMBERED_PAGES))("%s 的参数都分了类", (path, rule) => {
    const route = routes.find((r) => r.path === path);
    expect(Object.keys(rule.params).toSorted()).toEqual(route?.params);
  });
});

describe("记下页内的改动, 下次进入时补上", () => {
  const cases: {
    name: string;
    path: string;
    steps: [SearchBag, SearchBag][];
    enter?: string;
    link?: SearchBag;
    want: SearchBag | null;
  }[] = [
    {
      name: "演员页改过性别 → 下次还是这个性别",
      path: "/actors",
      steps: [[{}, { gender: ["male"] }]],
      want: { gender: ["male"] },
    },
    {
      name: "没改过 → 不补",
      path: "/actors",
      steps: [],
      want: null,
    },
    {
      name: "搜索词与页码不记",
      path: "/actors",
      steps: [[{}, { q: "abc", page: 3 }]],
      want: null,
    },
    {
      name: "筛选改回默认 → 不再补",
      path: "/actors",
      steps: [
        [{}, { gender: ["male"] }],
        [{ gender: ["male"] }, {}],
      ],
      want: null,
    },
    {
      name: "从带筛选的链接进来后只改显示方式 → 链接的筛选不记",
      path: "/meta",
      steps: [[{ tag_id: "3" }, { tag_id: "3", view: "list" }]],
      want: { view: "list" },
    },
    {
      name: "清除全部筛选 → 以前记下的其它筛选也清掉",
      path: "/meta",
      steps: [
        [{}, { vr: true }],
        [{ tag_id: "3" }, {}],
      ],
      want: null,
    },
    {
      name: "演员页清空筛选 (性别变成空名单 = 不限) → 记住不限, 其它筛选清掉",
      path: "/actors",
      steps: [
        [{}, { no_info: "yes" }],
        [{ user_tag_id: ["3"] }, { gender: [] }],
      ],
      want: { gender: [] },
    },
    {
      name: "排序的字段与方向成对记",
      path: "/meta",
      steps: [
        [{}, { sort_by: "number", order: "asc" }],
        [{ sort_by: "number", order: "asc" }, { sort_by: "score" }],
      ],
      want: { sort_by: "score" },
    },
    {
      name: "带筛选的链接只补显示方式与排序",
      path: "/meta",
      steps: [[{}, { view: "list", sort_by: "number", vr: true }]],
      link: { tag_id: "3" },
      want: { tag_id: "3", view: "list", sort_by: "number" },
    },
    {
      name: "带搜索词的链接同样不补筛选",
      path: "/actors",
      steps: [[{}, { gender: ["male"], view: "list" }]],
      link: { q: "abc" },
      want: { q: "abc", view: "list" },
    },
    {
      name: "链接指定了排序 → 不配上记住的方向",
      path: "/meta",
      steps: [[{}, { sort_by: "number", order: "asc" }]],
      link: { sort_by: "score" },
      want: null,
    },
    {
      name: "查询预设决定的列表 → 不记",
      path: "/meta",
      steps: [[{ saved_query_id: 1 }, { saved_query_id: 1, view: "list" }]],
      want: null,
    },
    {
      name: "打开查询预设 → 不补",
      path: "/meta",
      steps: [[{}, { view: "list" }]],
      link: { saved_query_id: 1 },
      want: null,
    },
    {
      name: "各分类共用显示方式, 筛选各记各的",
      path: "/catalog/tag",
      steps: [[{}, { view: "list", favorite: true }]],
      enter: "/catalog/studio",
      want: { view: "list" },
    },
    {
      name: "待处理的状态筛选与页签不记, 排序记",
      path: "/nfo-reviews",
      steps: [
        [{}, { status: "resolved", sort: "time" }],
        [{}, { tab: "outputs" }],
      ],
      want: { sort: "time" },
    },
    {
      name: "不记的页面",
      path: "/tasks",
      steps: [[{}, { view: "all" }]],
      want: null,
    },
    {
      name: "地址末尾多一条斜线也是同一页",
      path: "/actors/",
      steps: [[{}, { gender: ["male"] }]],
      enter: "/actors",
      want: { gender: ["male"] },
    },
  ];
  it.each(cases)("$name", ({ path, steps, enter, link, want }) => {
    for (const [before, after] of steps) recordChange(path, before, after);
    expect(filledSearch(enter ?? path, link ?? {})).toEqual(want);
  });

  it("「设为默认」优先于上次的选择", () => {
    recordChange("/meta", {}, { view: "list", vr: true });
    expect(filledSearch("/meta", {}, { sort_by: "number" })).toEqual({ sort_by: "number" });
  });

  it("清除「设为默认」后按当时看到的样子恢复", () => {
    recordChange("/meta", {}, { vr: true });
    rememberView("/meta", { view: "list", page: 3, q: "abc" });
    expect(filledSearch("/meta", {})).toEqual({ view: "list" });
  });

  it.each(["{oops", "[1]", "null", '"text"'])("存储内容损坏 (%s) → 当作没记过", (raw) => {
    window.localStorage.setItem("amane.last./actors", raw);
    expect(filledSearch("/actors", {})).toBeNull();
    recordChange("/actors", {}, { view: "list" });
    expect(filledSearch("/actors", {})).toEqual({ view: "list" });
  });
});

describe("有页签的页面: 各页签记各的", () => {
  const path = "/cloud115";

  it("换页签带来的参数变化不算改动; 回到页签时带上它自己的筛选", () => {
    recordChange(path, { tab: "files" }, { tab: "files", category: "video" });
    recordChange(path, { tab: "files", category: "video" }, { tab: "plan" });
    expect(tabView(path, "files")).toEqual({ category: "video" });
    expect(tabView(path, "plan")).toEqual({});
  });

  it("下次进入回到上次的页签与它的筛选", () => {
    recordChange(path, {}, { tab: "files" });
    recordChange(path, { tab: "files" }, { tab: "files", category: "video" });
    expect(filledSearch(path, {})).toEqual({ tab: "files", category: "video" });
  });

  it("链接指定了页签 → 只补那个页签的筛选", () => {
    recordChange(path, {}, { tab: "files" });
    recordChange(path, { tab: "plan" }, { tab: "plan", view: "copy" });
    expect(filledSearch(path, { tab: "plan" })).toEqual({ tab: "plan", view: "copy" });
  });

  it("没登记的页面没有可带的参数", () => {
    expect(tabView("/tasks", "schedules")).toEqual({});
  });
});

describe("转码与订阅的筛选 (R-58: 浏览类要记)", () => {
  it.each([
    ["/transcode", { status: "queued" }],
    ["/transcode", { tab: "originals", show: "all" }],
    ["/feeds", { nodedupe: true }],
  ] as [string, SearchBag][])("%s 记得 %j", (path, change) => {
    const before = change.tab === undefined ? {} : { tab: change.tab };
    if (change.tab !== undefined) recordChange(path, {}, before);
    recordChange(path, before, change);
    expect(filledSearch(path, {})).toEqual(change);
  });

  it("订阅「设为默认」连「合并相同番号」一起存", () => {
    const saved = feedListDefaults({ nodedupe: true, page: 2 } as never);
    expect(saved.nodedupe).toBe(true);
    expect("page" in saved).toBe(false);
  });
});

describe("页签各有自己地址的页面: 记得上次在哪个页签", () => {
  async function visit(paths: string[]) {
    const root = createRootRoute();
    const at = (path: string) => createRoute({ getParentRoute: () => root, path });
    const router = createRouter({
      routeTree: root.addChildren(
        [
          "/meta",
          "/series-gaps",
          "/series-gaps/$facetId",
          "/feeds",
          "/feeds/sources",
          "/",
          "/saved-queries",
          "/catalog",
          "/catalog/$kind",
          "/actors",
        ].map(at),
      ),
      history: createMemoryHistory({ initialEntries: ["/actors"] }),
    });
    installLastView(router);
    await act(async () => {
      render(<RouterProvider router={router} />);
    });
    for (const to of paths) await act(() => router.navigate({ to }));
  }

  it.each([
    ["/meta", ["/meta", "/series-gaps", "/actors"], "/series-gaps"],
    ["/meta", ["/series-gaps", "/meta", "/actors"], "/meta"],
    ["/meta", ["/series-gaps", "/series-gaps/3"], "/series-gaps"],
    ["/feeds", ["/feeds/sources", "/actors"], "/feeds/sources"],
    ["/", ["/saved-queries", "/actors"], "/saved-queries"],
    ["/catalog", ["/catalog/tag", "/actors"], "/catalog/tag"],
    ["/catalog", ["/catalog/tag", "/catalog"], "/catalog"],
    ["/actors", ["/actors"], null],
    ["/meta", [], null],
  ])("侧栏 %s: 走过 %j → %s", async (entry, paths, want) => {
    await visit(paths);
    expect(sectionTarget(entry)).toBe(want);
  });
});

describe("接上路由", () => {
  async function open(initial: string) {
    const root = createRootRoute({
      beforeLoad: ({ location, preload }) => {
        const search = restoreOnEntry(location, preload);
        if (search != null) {
          throw redirect({
            to: location.pathname,
            search: search as never,
            state: { lastView: "filled" },
            replace: true,
          });
        }
      },
    });
    const actors = createRoute({
      getParentRoute: () => root,
      path: "/actors",
      validateSearch: z.object({
        view: z.enum(["grid", "list"]).optional(),
        gender: z.array(z.string()).optional(),
        page: z.number().optional(),
        q: z.string().optional(),
      }),
    });
    const other = createRoute({ getParentRoute: () => root, path: "/manual" });
    const history = createMemoryHistory({ initialEntries: [initial] });
    const router = createRouter({ routeTree: root.addChildren([actors, other]), history });
    installLastView(router);
    await act(async () => {
      render(<RouterProvider router={router} />);
    });
    const search = (): SearchBag => ({ ...router.state.location.search });
    const go = (to: "/actors" | "/manual", next: SearchBag = {}, state = {}) =>
      act(() => router.navigate({ to, search: next as never, state }));
    const back = () => act(async () => history.back());
    return { router, history, search, go, back };
  }

  it("改过性别, 离开再进来还在; 只占一条历史", async () => {
    const { history, search, go } = await open("/actors");
    expect(search()).toEqual({});
    await go("/actors", { gender: ["male"], page: 2 });
    await go("/manual");
    await go("/actors");
    expect(search()).toEqual({ gender: ["male"] });
    expect(history.length).toBe(4);
  });

  it("重新打开程序也还在", async () => {
    const first = await open("/actors");
    await first.go("/actors", { view: "list" });
    const second = await open("/actors");
    expect(second.search()).toEqual({ view: "list" });
  });

  it("后退沿用当时的地址, 不补后来的选择", async () => {
    const { router, search, go, back } = await open("/actors");
    await go("/manual");
    await go("/actors", { gender: ["male"] });
    await go("/actors", { gender: ["female"] });
    await back();
    expect(search()).toEqual({ gender: ["male"] });
    await back();
    await back();
    expect(router.state.location.pathname).toBe("/actors");
    expect(search()).toEqual({});
  });

  it("已在这一页时再点侧栏: 清掉搜索词与页码, 保留上次的选择", async () => {
    const { search, go } = await open("/actors");
    await go("/actors", { gender: ["male"] });
    await go("/actors", { gender: ["male"], q: "abc", page: 2 });
    await go("/actors", {}, { lastView: "arrive" });
    expect(search()).toEqual({ gender: ["male"] });
  });

  it("页内清除筛选后不会被补回来", async () => {
    const { search, go } = await open("/actors");
    await go("/actors", { gender: ["male"] });
    await go("/actors", {});
    expect(search()).toEqual({});
    await go("/manual");
    await go("/actors");
    expect(search()).toEqual({});
  });

  it("存的值过不了页面校验 (选项已去掉) → 只丢这一个", async () => {
    window.localStorage.setItem(
      "amane.last./actors",
      JSON.stringify({ view: "gone", gender: ["male"] }),
    );
    const { search } = await open("/actors");
    expect(search()).toEqual({ gender: ["male"] });
  });

  it("设了默认 → 进入时用默认; 「上次的选择」不参与", async () => {
    window.localStorage.setItem("amane.last./actors", JSON.stringify({ gender: ["male"] }));
    const actors = actorListDefaultsSchema.parse({ view: "list" });
    useUIStore.setState({ listDefaults: { ...noDefaults, actors } });
    const { search } = await open("/actors");
    expect(search().view).toBe("list");
    expect(search().gender).toBeUndefined();
  });
});
