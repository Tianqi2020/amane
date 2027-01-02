/**
 * (fork) 搬过的页面: 旧地址 → 新地址, 一步到最终位置. 根路由 (`routes/__root.tsx`) 进页面前查一次,
 * 收藏的地址、手册与旧通知里的链接照常可用; 界面里自己的链接直接写新地址, 不经过这里.
 */

export interface MovedTarget {
  to: string;
  search: Record<string, unknown>;
}

interface MovedPage {
  from: string;
  /** 只在地址带着这些参数值时才算 (同一页的某个分页或面板搬走了). */
  when?: Readonly<Record<string, string>>;
  to: string;
  /** 新位置要带的参数; 其余旧参数原样保留, `when` 里的不再带. */
  search?: Readonly<Record<string, string>>;
}

export const MOVED_PAGES: readonly MovedPage[] = [
  { from: "/logs", to: "/data", search: { tab: "logs" } },
  { from: "/network", to: "/settings", search: { section: "network" } },
  { from: "/plugins", to: "/settings", search: { section: "plugins" } },
  { from: "/schedules", to: "/tasks", search: { tab: "schedules" } },
  { from: "/lineage", to: "/data", search: { tab: "lineage" } },
  { from: "/system", when: { tab: "logs" }, to: "/data", search: { tab: "logs" } },
  { from: "/system", when: { tab: "data" }, to: "/data" },
  { from: "/system", when: { tab: "lineage" }, to: "/data", search: { tab: "lineage" } },
  // 「连接与网络」的上半部分是登录与连接.
  { from: "/system", when: { tab: "network" }, to: "/settings", search: { section: "accounts" } },
  { from: "/system", to: "/settings", search: { section: "accounts" } },
  {
    from: "/settings",
    when: { section: "connections" },
    to: "/settings",
    search: { section: "accounts" },
  },
  {
    from: "/settings",
    when: { section: "javlibrary_sync" },
    to: "/feeds/sources",
    search: { panel: "javlibrary" },
  },
  {
    from: "/forum-links",
    when: { tab: "javlibrary" },
    to: "/feeds/sources",
    search: { panel: "javlibrary" },
  },
];

/** 地址搬走了就给新位置, 没搬返回 null. */
export function movedTo(
  pathname: string,
  search: Readonly<Record<string, unknown>>,
): MovedTarget | null {
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, "") : pathname;
  const hit = MOVED_PAGES.find(
    (page) =>
      page.from === path &&
      Object.entries(page.when ?? {}).every(([key, value]) => search[key] === value),
  );
  if (hit == null) return null;
  const kept = Object.entries(search).filter(([key]) => !Object.hasOwn(hit.when ?? {}, key));
  return { to: hit.to, search: { ...Object.fromEntries(kept), ...hit.search } };
}
