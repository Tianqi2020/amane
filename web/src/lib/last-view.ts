/**
 * (fork) 记住每个页面上次的选择 (显示方式、排序、筛选、页签), 下次进入时恢复. 登记表见 `lib/last-view-pages.ts`.
 *
 * 地址仍是列表状态的唯一事实来源, 页面不直接读这里:
 * - 记: 同一页内地址参数变化时, 只把变了的参数写入本机存储 (`installLastView`).
 * - 恢复: 进入页面时由根路由 (`routes/__root.tsx`) 把缺的参数补进地址. 侧栏「设为默认」的参数优先于上次的选择.
 *   后退 / 前进与刷新沿用地址原样, 不补.
 * - 带着筛选或搜索词的链接 (标签、演员、全局搜索) 只补显示方式与排序; 看这样的列表也不会改掉记住的筛选.
 *
 * 每页一条 localStorage, 写时现读: 多个窗口各改各的页面不会互相覆盖.
 */
import type { AnyRouter } from "@tanstack/react-router";
import type { NavListDefaults } from "@/lib/nav-defaults";
import {
  type PageRule,
  type ParamKind,
  REMEMBERED_PAGES,
  SECTION_PAGES,
} from "@/lib/last-view-pages";
import { useUIStore } from "@/stores/ui";

declare module "@tanstack/react-router" {
  interface HistoryState {
    /**
     * `arrive`: 即使已在这一页, 也当作从别处进入 (侧栏、标签徽标、全局搜索用): 补上缺的参数, 不当作页内改动记下.
     * `filled`: 这个地址已经补过, 不再补也不记.
     */
    lastView?: "arrive" | "filled";
  }
}

export type SearchBag = Record<string, unknown>;

const PREFIX = "amane.last.";

interface PageMatch {
  pattern: string;
  path: string;
  rule: PageRule;
}

function trimSlash(pathname: string): string {
  return pathname.length > 1 ? pathname.replace(/\/+$/, "") : pathname;
}

function matches(pattern: string, path: string): boolean {
  const wanted = pattern.split("/");
  const segments = path.split("/");
  return (
    wanted.length === segments.length &&
    wanted.every((part, i) => (part.startsWith("$") ? segments[i] !== "" : part === segments[i]))
  );
}

function matchPage(pathname: string): PageMatch | null {
  const path = trimSlash(pathname);
  for (const [pattern, rule] of Object.entries(REMEMBERED_PAGES)) {
    if (matches(pattern, path)) return { pattern, path, rule };
  }
  return null;
}

/** 进了某个页签页: 记下它是所属那一项上次停留的页签. */
function recordSection(pathname: string): void {
  const path = trimSlash(pathname);
  for (const [entry, members] of Object.entries(SECTION_PAGES)) {
    if (members.some((pattern) => matches(pattern, path))) write(`section${entry}`, { path });
  }
}

/** 侧栏 `entry` 这一项上次停留在哪个页签页; 没记过返回 null. */
export function sectionTarget(entry: string): string | null {
  const members = SECTION_PAGES[entry];
  const { path } = read(`section${entry}`);
  if (members === undefined || typeof path !== "string") return null;
  return members.some((pattern) => matches(pattern, path)) ? path : null;
}

function read(scope: string): SearchBag {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(PREFIX + scope) ?? "{}");
    return typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)
      ? Object.fromEntries(Object.entries(parsed))
      : {};
  } catch {
    return {}; // 存储不可用或内容损坏: 当作没记过
  }
}

function write(scope: string, values: SearchBag): void {
  try {
    if (Object.keys(values).length === 0) window.localStorage.removeItem(PREFIX + scope);
    else window.localStorage.setItem(PREFIX + scope, JSON.stringify(values));
  } catch {
    // 写不进去就不记
  }
}

function patch(scope: string, next: SearchBag): void {
  const merged = { ...read(scope), ...next };
  write(scope, Object.fromEntries(Object.entries(merged).filter(([, v]) => v !== undefined)));
}

function tabOf(rule: PageRule, search: SearchBag): string | undefined {
  if (rule.perTab === undefined) return undefined;
  const raw = search[rule.perTab.param];
  return typeof raw === "string" ? raw : rule.perTab.fallback;
}

/** 某类参数记在哪一条里. */
function scopeOf({ pattern, path, rule }: PageMatch, kind: ParamKind, tab?: string): string {
  if (kind === "tab") return path;
  const base = rule.sharedLook && (kind === "look" || kind === "sort") ? pattern : path;
  return tab === undefined ? base : `${base}#${tab}`;
}

function paramsOf(rule: PageRule, ...kinds: ParamKind[]): string[] {
  return Object.entries(rule.params)
    .filter(([, kind]) => kinds.includes(kind))
    .map(([param]) => param);
}

function same(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/** 页内的一次地址变化: 把变了的参数记下来. */
export function recordChange(pathname: string, before: SearchBag, after: SearchBag): void {
  const page = matchPage(pathname);
  if (page === null) return;
  const { rule } = page;
  // 查询预设决定的列表: 地址里的筛选不是用户在这一页选的.
  if (before.saved_query_id !== undefined || after.saved_query_id !== undefined) return;
  const changed = (params: readonly string[]) => params.some((p) => !same(before[p], after[p]));

  const tabs = paramsOf(rule, "tab");
  if (changed(tabs)) {
    patch(scopeOf(page, "tab"), Object.fromEntries(tabs.map((p) => [p, after[p]])));
  }
  const tab = tabOf(rule, after);
  // 换了页签: 其余参数的变化是换页签带来的, 不是对这一页签的改动.
  if (tab !== tabOf(rule, before)) return;

  for (const kind of ["look", "sort"] as const) {
    const params = paramsOf(rule, kind);
    // 排序的字段与方向成对记, 只记一半会配上旧的方向.
    if (changed(params)) {
      patch(scopeOf(page, kind, tab), Object.fromEntries(params.map((p) => [p, after[p]])));
    }
  }

  const filters = paramsOf(rule, "filter");
  if (changed(filters)) {
    // 演员页「清空筛选」把性别设成空名单 (不限), 也算清空.
    const cleared = filters.every((p) => after[p] === undefined || same(after[p], []));
    patch(
      scopeOf(page, "filter", tab),
      Object.fromEntries(
        filters
          .filter((p) => cleared || !same(before[p], after[p]))
          .map((p) => [p, after[p]] as const),
      ),
    );
  }
}

/** 把当前地址里该记的都记下来 (清除「设为默认」时用: 之后按现在看到的样子恢复). */
export function rememberView(pathname: string, search: SearchBag): void {
  const page = matchPage(pathname);
  if (page === null || search.saved_query_id !== undefined) return;
  const tab = tabOf(page.rule, search);
  for (const kind of ["tab", "look", "sort", "filter"] as const) {
    const params = paramsOf(page.rule, kind);
    if (params.length === 0) continue;
    patch(scopeOf(page, kind, tab), Object.fromEntries(params.map((p) => [p, search[p]])));
  }
}

function remembered(page: PageMatch, tab: string | undefined): SearchBag {
  const pick = (kind: ParamKind) => {
    const stored = read(scopeOf(page, kind, tab));
    return paramsOf(page.rule, kind)
      .filter((p) => stored[p] !== undefined)
      .map((p) => [p, stored[p]] as const);
  };
  return Object.fromEntries([...pick("tab"), ...pick("look"), ...pick("sort"), ...pick("filter")]);
}

/** 换到某个页签时要带上的参数: 那个页签自己上次的筛选与排序. */
export function tabView(pathname: string, tab: string): SearchBag {
  const page = matchPage(pathname);
  if (page === null) return {};
  const tabs = paramsOf(page.rule, "tab");
  return Object.fromEntries(
    Object.entries(remembered(page, tab)).filter(([param]) => !tabs.includes(param)),
  );
}

/**
 * 进入页面时补全地址: 返回补好的参数, 没有可补的返回 null.
 * `defaults` 是侧栏「设为默认」存的参数, 有就只用它.
 */
export function filledSearch(
  pathname: string,
  search: SearchBag,
  defaults?: SearchBag,
): SearchBag | null {
  const page = matchPage(pathname);
  if (page === null || search.saved_query_id !== undefined) return null;
  const { rule } = page;
  const given = (...kinds: ParamKind[]) =>
    paramsOf(rule, ...kinds).some((p) => p !== rule.perTab?.param && search[p] !== undefined);
  const byLink = given("filter", "once");

  const tabParam = rule.perTab?.param;
  const lastTab = byLink ? undefined : read(scopeOf(page, "tab"))[tabParam ?? ""];
  const tab = tabOf(
    rule,
    tabParam === undefined || search[tabParam] !== undefined ? search : { [tabParam]: lastTab },
  );
  const source = defaults ?? remembered(page, tab);
  const added = Object.entries(source).filter(([param, value]) => {
    if (value === undefined || search[param] !== undefined) return false;
    switch (rule.params[param]) {
      case "look":
        return true;
      case "sort":
        // 链接指定了排序就整套照它的, 不配上记住的方向.
        return !given("sort");
      case "filter":
      case "tab":
        return !byLink;
      default:
        return false;
    }
  });
  return added.length === 0 ? null : { ...search, ...Object.fromEntries(added) };
}

const DEFAULTS_KEY: Readonly<Record<string, keyof NavListDefaults>> = {
  "/meta": "meta",
  "/actors": "actors",
  "/feeds": "feeds",
};

function listDefaults(pathname: string): SearchBag | undefined {
  const page = matchPage(pathname);
  if (page === null || !Object.hasOwn(DEFAULTS_KEY, page.pattern)) return undefined;
  return useUIStore.getState().listDefaults[DEFAULTS_KEY[page.pattern]];
}

/** 从别处进入 `pathname` 时会补上的全部参数; 页签之类要另外指定的, 由调用方覆盖并把 `lastView` 标成 `filled`. */
export function enterView(pathname: string): SearchBag {
  return filledSearch(pathname, {}, listDefaults(pathname)) ?? {};
}

interface Entry {
  pathname: string;
  searchStr: string;
  state: { lastView?: "arrive" | "filled" };
}

/** 整页加载时是刷新或后退 / 前进 (地址原样), 不是新打开. */
function isReturning(): boolean {
  const [entry] = performance.getEntriesByType?.("navigation") ?? [];
  return (
    entry !== undefined &&
    "type" in entry &&
    (entry.type === "reload" || entry.type === "back_forward")
  );
}

let onEntry: ((location: Entry, preload: boolean) => SearchBag | null) | null = null;

/** 根路由进页面前调用: 要补参数时返回补好的地址参数. `installLastView` 之前恒为 null. */
export function restoreOnEntry(location: Entry, preload: boolean): SearchBag | null {
  return onEntry?.(location, preload) ?? null;
}

/** 建好 router 后装一次: 监听页内变化, 并判断一次跳转是不是「进入页面」. */
export function installLastView(router: AnyRouter): void {
  const rawSearch = (location: Entry): SearchBag => router.options.parseSearch(location.searchStr);
  let last: { path: string; search: SearchBag } | null = null;
  let traversing = false;
  let entering = false;

  /** 存的值要过得了目标页自己的校验 (升级后去掉的选项、改了名的排序字段), 过不了的不补. */
  const valid = (pathname: string, param: string, value: unknown): boolean => {
    const [, , route] = router.getMatchedRoutes(pathname);
    const validate: unknown = route?.options.validateSearch;
    if (typeof validate !== "object" || validate === null || !("safeParse" in validate)) {
      return true;
    }
    const { safeParse } = validate;
    if (typeof safeParse !== "function") return true;
    return safeParse.call(validate, { [param]: value }).success === true;
  };

  router.history.subscribe(({ action }: { action: { type: string } }) => {
    traversing = action.type === "BACK" || action.type === "FORWARD" || action.type === "GO";
  });
  router.subscribe("onBeforeNavigate", ({ toLocation }) => {
    const path = toLocation.pathname;
    const search = rawSearch(toLocation);
    const mark = toLocation.state.lastView;
    if (last === null) entering = !isReturning();
    else entering = !traversing && (last.path !== path || mark === "arrive");
    if (last !== null && last.path === path && mark === undefined) {
      recordChange(path, last.search, search);
    }
    last = { path, search };
    recordSection(path);
  });

  onEntry = (location, preload) => {
    if (location.state.lastView === "filled") return null;
    const arriving = preload
      ? last?.path !== location.pathname || location.state.lastView === "arrive"
      : entering;
    if (!arriving) return null;
    const search = rawSearch(location);
    const filled = filledSearch(location.pathname, search, listDefaults(location.pathname));
    if (filled === null) return null;
    const kept = Object.entries(filled).filter(
      ([param, value]) => search[param] !== undefined || valid(location.pathname, param, value),
    );
    return kept.length === Object.keys(search).length ? null : Object.fromEntries(kept);
  };
}
