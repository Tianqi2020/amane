/** (fork) 顶栏搜索里的「页面」: 侧栏各页、别页的页签与改过名、搬过家的旧叫法. */
import type { ParseKeys } from "i18next";
import type { NavGroup } from "@/components/layout/app-shell";
import { TAB_PAGES } from "@/components/layout/nav-layout";
import { foldText } from "@/lib/fold-text";

type CommonKey = ParseKeys<"common">;

export interface PageEntry {
  /** 清单内唯一, 也用来查别名 (`common:nav.aliases.*`). */
  id: string;
  labelKey: CommonKey;
  /** 所在的页; 自己占一页的没有. */
  ofKey?: CommonKey;
  to: string;
  search?: Record<string, string>;
}

/** 不占侧栏、也没有自己地址的页签. 设置里的各页由设置搜索给. */
const TABS: readonly PageEntry[] = [
  {
    id: "logs",
    labelKey: "nav.logs",
    ofKey: "nav.logsAndData",
    to: "/data",
    search: { tab: "logs" },
  },
  { id: "usage", labelKey: "nav.dataUsage", ofKey: "nav.logsAndData", to: "/data" },
  {
    id: "trash",
    labelKey: "nav.trash",
    ofKey: "nav.logsAndData",
    to: "/data",
    search: { tab: "trash" },
  },
  {
    id: "history",
    labelKey: "nav.history",
    ofKey: "nav.logsAndData",
    to: "/data",
    search: { tab: "history" },
  },
  {
    id: "lineage",
    labelKey: "nav.lineage",
    ofKey: "nav.logsAndData",
    to: "/data",
    search: { tab: "lineage" },
  },
  {
    id: "recompute",
    labelKey: "nav.recompute",
    ofKey: "nav.logsAndData",
    to: "/data",
    search: { tab: "recompute" },
  },
  {
    id: "schedules",
    labelKey: "nav.schedules",
    ofKey: "nav.tasks",
    to: "/tasks",
    search: { tab: "schedules" },
  },
  { id: "manual", labelKey: "nav.manual", to: "/manual" },
];

/** `/nfo-reviews` → `nfo-reviews`; 首页是助理. */
const idOf = (to: string) => (to === "/" ? "assistant" : to.slice(1));

/** 能搜到的页面, 设置里隐藏了的不列. */
export function searchablePages(
  groups: readonly NavGroup[],
  isVisible: (to: string) => boolean,
): PageEntry[] {
  const items = groups.flatMap((group) => group.items);
  const label = new Map(items.map((item) => [item.to, item.labelKey]));
  return [
    ...items.map((item) => ({ id: idOf(item.to), labelKey: item.labelKey, to: item.to })),
    ...TAB_PAGES.map((page) => ({
      id: idOf(page.to),
      labelKey: page.labelKey,
      ofKey: label.get(page.of),
      to: page.to,
    })),
    ...TABS,
  ].filter((page) => isVisible(page.to));
}

/** 名称或旧叫法里有这个词的页面, 名称对得上的在前. */
export function searchPages(
  pages: readonly PageEntry[],
  term: string,
  text: (page: PageEntry) => { label: string; aliases: string },
): PageEntry[] {
  const word = foldText(term);
  if (word === "") return [];
  return pages
    .map((page, order) => {
      const { label, aliases } = text(page);
      const name = foldText(label);
      const points =
        name === word ? 3 : name.includes(word) ? 2 : foldText(aliases).includes(word) ? 1 : 0;
      return { page, order, points };
    })
    .filter((hit) => hit.points > 0)
    .sort((a, b) => b.points - a.points || a.order - b.order)
    .map((hit) => hit.page);
}
