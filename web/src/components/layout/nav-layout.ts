/**
 * (fork) 页面归属登记表: 每个页面在界面的哪里. 侧栏只由这里决定, 上游 `app-shell.tsx` 的 NAV_GROUPS 保持原样,
 * 只用来取名称与图标 —— 上游给已有页面改名、换图标时自动跟随.
 *
 * 上游新增页面时: 路由表 (`routeTree.gen.ts`) 多出一个地址而这里没登记, `pnpm check` (tsc) 在 `placementCheck`
 * 报出缺的地址. 按它做什么放进 SIDEBAR 的某一组, 或在 PLACED 里写明从哪里进. 步骤见 docs/dev/fork-settings-layout.md.
 *
 * 分组口径: 浏览 = 看库里已有的; 获取 = 找新片、下载、订阅; 处理 = 扫描 → 审核 → 任务; 系统 = 程序自己的状态、数据与设置.
 */
import {
  IconBooks,
  IconCloud,
  IconDatabase,
  IconDownload,
  IconGitCompare,
  IconServerCog,
  IconSettings,
  type Icon,
} from "@tabler/icons-react";
import type { ParseKeys } from "i18next";
import type { NavGroup, NavItem } from "@/components/layout/app-shell";
import type { FileRoutesByTo } from "@/routeTree.gen";

export type PagePath = keyof FileRoutesByTo;

interface SidebarItem {
  to: PagePath;
  /** 上游没有这一项, 或要换个说法时才写; 不写就取上游 NAV_GROUPS 里同地址那一项的. */
  labelKey?: ParseKeys<"common">;
  icon?: Icon;
}

interface SidebarGroup {
  key: string;
  labelKey: ParseKeys<"common">;
  items: readonly SidebarItem[];
}

export const SIDEBAR = [
  {
    key: "browse",
    labelKey: "nav.groups.browse",
    items: [
      { to: "/" },
      { to: "/meta" },
      { to: "/actors" },
      { to: "/catalog" },
      { to: "/saved-queries" },
    ],
  },
  {
    key: "fetch",
    labelKey: "nav.groups.fetch",
    items: [
      { to: "/series-gaps", labelKey: "nav.seriesGaps", icon: IconBooks },
      { to: "/forum-links", labelKey: "nav.forumLinks", icon: IconDownload },
      // 阅读与订阅源是同一页的两个分页, 分页条在 routes/feeds.tsx.
      { to: "/feeds", labelKey: "nav.rss" },
    ],
  },
  {
    key: "process",
    labelKey: "nav.groups.process",
    items: [
      { to: "/libraries" },
      { to: "/cloud115", labelKey: "nav.cloud115", icon: IconCloud },
      { to: "/nfo-reviews", labelKey: "nav.nfoReviews", icon: IconGitCompare },
      { to: "/tasks" },
    ],
  },
  {
    key: "system",
    labelKey: "nav.groups.system",
    items: [
      { to: "/system", labelKey: "nav.system", icon: IconServerCog },
      { to: "/data", labelKey: "nav.data", icon: IconDatabase },
      { to: "/plugins" },
      { to: "/settings", labelKey: "nav.settings", icon: IconSettings },
    ],
  },
] as const satisfies readonly SidebarGroup[];

type SidebarPath = (typeof SIDEBAR)[number]["items"][number]["to"];

/** 不占侧栏的页面从哪里进. `movedTo` 的地址由 lib/moved-pages.ts 转走, 页面内容在那一页的分页里. */
type Placement =
  | { header: true }
  | { tabOf: SidebarPath }
  | { detailOf: PagePath }
  | { movedTo: SidebarPath };

export const PLACED = {
  "/manual": { header: true },
  "/client": { header: true },
  "/feeds/sources": { tabOf: "/feeds" },
  "/meta/$metadataId": { detailOf: "/meta" },
  "/actors/$actorId": { detailOf: "/actors" },
  "/catalog/$kind": { detailOf: "/catalog" },
  "/catalog/$kind/$facetId": { detailOf: "/catalog/$kind" },
  "/saved-queries/$queryId": { detailOf: "/saved-queries" },
  "/libraries/$libraryId": { detailOf: "/libraries" },
  "/series-gaps/$facetId": { detailOf: "/series-gaps" },
  "/series-gaps/catalog/$catalogId": { detailOf: "/series-gaps" },
  "/logs": { movedTo: "/system" },
  "/network": { movedTo: "/system" },
  "/schedules": { movedTo: "/tasks" },
} as const satisfies Partial<Record<Exclude<PagePath, SidebarPath>, Placement>>;

/** 报错时把鼠标放在 `placementCheck` 上看缺的是哪些地址, 登记到上面. */
type Unplaced = Exclude<PagePath, SidebarPath | keyof typeof PLACED>;
const placementCheck: [Unplaced] extends [never] ? true : Unplaced = true;
void placementCheck;

/** 按登记表排侧栏. 登记了却找不到名称或图标 (上游删掉了那一项) 时抛错, 由单元测试挡住. */
export function arrangeNav(upstream: readonly NavGroup[]): NavGroup[] {
  const known = new Map(upstream.flatMap((group) => group.items).map((item) => [item.to, item]));
  const groups: readonly SidebarGroup[] = SIDEBAR;
  return groups.map((group) => ({
    key: group.key,
    labelKey: group.labelKey,
    items: group.items.map((item): NavItem => {
      const base = known.get(item.to);
      const labelKey = item.labelKey ?? base?.labelKey;
      const icon = item.icon ?? base?.icon;
      if (labelKey == null || icon == null) {
        throw new Error(`侧栏登记的 ${item.to} 没有名称或图标: 上游 NAV_GROUPS 里已没有这一项`);
      }
      return { to: item.to, labelKey, icon };
    }),
  }));
}
