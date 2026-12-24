/**
 * (fork) 页面归属登记表: 每个页面在界面的哪里. 侧栏只由这里决定, 上游 `app-shell.tsx` 的 NAV_GROUPS 保持原样,
 * 只用来取名称与图标 —— 上游给已有页面改名、换图标时自动跟随.
 *
 * 上游新增页面时: 路由表 (`routeTree.gen.ts`) 多出一个地址而这里没登记, `pnpm check` (tsc) 在 `placementCheck`
 * 报出缺的地址. 按它做什么放进 SIDEBAR 的某一组, 或在 PLACED 里写明从哪里进. 步骤见 docs/dev/fork-settings-layout.md.
 *
 * 分组口径: 浏览 = 看库里已有的; 获取 = 下载与订阅; 文件 = 本机与网盘上的文件; 进度 = 等你处理的和正在跑的; 程序 = 日志、数据与设置.
 */
import {
  IconCloud,
  IconDatabase,
  IconDownload,
  IconGitCompare,
  IconSettings,
  IconTransform,
  IconBookmark,
  IconBooks,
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
    // 助理放最后: 它的「查询预设」是它自己的页签.
    items: [
      { to: "/meta" },
      { to: "/actors" },
      { to: "/catalog" },
      { to: "/", labelKey: "nav.assistant" },
    ],
  },
  {
    key: "fetch",
    labelKey: "nav.groups.fetch",
    items: [
      { to: "/forum-links", labelKey: "nav.forumLinks", icon: IconDownload },
      // 阅读与订阅源是同一页的两个分页, 分页条在 routes/feeds.tsx.
      { to: "/feeds", labelKey: "nav.rss" },
    ],
  },
  {
    key: "files",
    labelKey: "nav.groups.files",
    items: [
      { to: "/libraries" },
      { to: "/cloud115", labelKey: "nav.cloud115", icon: IconCloud },
      { to: "/transcode", labelKey: "nav.transcode", icon: IconTransform },
    ],
  },
  {
    key: "progress",
    labelKey: "nav.groups.progress",
    items: [
      { to: "/nfo-reviews", labelKey: "nav.nfoReviews", icon: IconGitCompare },
      { to: "/tasks" },
    ],
  },
  {
    key: "program",
    labelKey: "nav.groups.program",
    items: [
      { to: "/data", labelKey: "nav.logsAndData", icon: IconDatabase },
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
  "/series-gaps": { tabOf: "/meta" },
  "/saved-queries": { tabOf: "/" },
  "/meta/$metadataId": { detailOf: "/meta" },
  "/actors/$actorId": { detailOf: "/actors" },
  "/catalog/$kind": { detailOf: "/catalog" },
  "/catalog/$kind/$facetId": { detailOf: "/catalog/$kind" },
  "/saved-queries/$queryId": { detailOf: "/saved-queries" },
  "/libraries/$libraryId": { detailOf: "/libraries" },
  "/series-gaps/$facetId": { detailOf: "/series-gaps" },
  "/series-gaps/catalog/$catalogId": { detailOf: "/series-gaps" },
  "/logs": { movedTo: "/data" },
  "/network": { movedTo: "/settings" },
  "/system": { movedTo: "/settings" },
  "/plugins": { movedTo: "/settings" },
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

/** 是别页的页签、自己有名字的页面: 侧栏高亮、面包屑与搜索用. `of` 与 PLACED 的 tabOf 一致, 由单元测试核对. */
export const TAB_PAGES: readonly (NavItem & { of: SidebarPath })[] = [
  { to: "/series-gaps", of: "/meta", labelKey: "nav.seriesGaps", icon: IconBooks },
  { to: "/saved-queries", of: "/", labelKey: "nav.savedQueries", icon: IconBookmark },
];

const under = (pathname: string, to: string) => pathname === to || pathname.startsWith(`${to}/`);

/** 去掉设置里隐藏的功能; 所在的页被隐藏了的页签 (助理隐藏时的「查询预设」) 自己占一项, 免得没有入口. */
export function visibleNav(
  groups: readonly NavGroup[],
  isVisible: (to: string) => boolean,
): NavGroup[] {
  return groups
    .map((group) => ({
      ...group,
      items: group.items.flatMap((item): NavItem[] => {
        if (isVisible(item.to)) return [item];
        return TAB_PAGES.filter((page) => page.of === item.to && isVisible(page.to)).map(
          ({ of: _parent, ...page }) => page,
        );
      }),
    }))
    .filter((group) => group.items.length > 0);
}

/** 当前地址该高亮侧栏里的哪一项. */
export function navOwner(pathname: string, items: readonly NavItem[]): string | null {
  const direct = items
    .filter((item) => (item.to === "/" ? pathname === "/" : under(pathname, item.to)))
    .sort((a, b) => b.to.length - a.to.length)[0];
  return direct?.to ?? TAB_PAGES.find((page) => under(pathname, page.to))?.of ?? null;
}
