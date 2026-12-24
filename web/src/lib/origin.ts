// (fork) 详情页的「来处」: 从别的功能页点进影片 / 演员 / 分类详情时, 地址带 `from` (站内相对地址),
// 详情页面包屑第一节换成来处名称, 点击回到该地址. 详情页之间互跳时原样带下去.
import { useRouterState } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { createContext, useContext, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { SIDEBAR_GROUPS } from "@/components/layout/app-shell";
import { TAB_PAGES } from "@/components/layout/nav-layout";

/** 只接受站内相对地址: 以 `/` 开头, 不能是 `//` 或 `/\` (协议相对, 会跳到别的站点). */
export function isSafeOrigin(from: string): boolean {
  return from.startsWith("/") && !from.startsWith("//") && !from.startsWith("/\\");
}

/** 路由 search schema 里声明 `from` 用的校验: 不合规按未提供处理. */
export const originSearchParam = z.string().refine(isSafeOrigin).optional().catch(undefined);

const NFO_TAB_KEYS = {
  nfo: "tabs.nfo",
  series: "tabs.series",
  duplicates: "tabs.duplicates",
  identity: "tabs.identity",
  facetDedup: "tabs.facetDedup",
  costars: "tabs.costars",
  unmask: "tabs.unmask",
  unresolved: "tabs.unresolved",
  images: "tabs.images",
  outputs: "tabs.outputs",
  placeholders: "tabs.placeholders",
} as const satisfies Record<string, ParseKeys<"nfoReviews">>;

/** 带分页的页面: 面包屑写成「日志与数据 › 日志」「任务 › 定时任务」. 没列的分页只写页名. */
const PAGE_TAB_KEYS = {
  "/data": {
    logs: "nav.logs",
    usage: "nav.dataUsage",
    trash: "nav.trash",
    lineage: "nav.lineage",
    recompute: "nav.recompute",
  },
  "/tasks": { schedules: "nav.schedules" },
} as const satisfies Record<string, Record<string, ParseKeys<"common">>>;

function pageTabKey(to: string, tab: string | null): ParseKeys<"common"> | undefined {
  const pages: Readonly<Record<string, Readonly<Record<string, ParseKeys<"common">>>>> =
    PAGE_TAB_KEYS;
  const keys = Object.hasOwn(pages, to) ? pages[to] : undefined;
  return keys != null && tab != null && Object.hasOwn(keys, tab) ? keys[tab] : undefined;
}

function isNfoTab(tab: string | null): tab is keyof typeof NFO_TAB_KEYS {
  return tab != null && Object.hasOwn(NFO_TAB_KEYS, tab);
}

/** 当前地址 (路径 + search), 用作从本页点进详情时的 `from`. */
export function useCurrentOrigin(): string {
  return useRouterState({ select: (s) => `${s.location.pathname}${s.location.searchStr}` });
}

/** 从本页链到详情页时用: 作为链接 `search` 的 `from` 部分. 列表页自己点进详情不用它. */
export function useFromHere(): { from: string } {
  const from = useCurrentOrigin();
  return useMemo(() => ({ from }), [from]);
}

/**
 * 页面自己没有 `from` 参数、却要让内嵌的影片卡片指回本页时, 用 Provider 提供来处
 * (例: 系列补全里的系列详情, 影片详情的面包屑回到该系列页).
 */
export const OriginOverrideContext = createContext<string | undefined>(undefined);

/** 详情页内部再跳到别的详情页时用: 把当前页收到的 `from` 原样带下去 (没有则为空对象). */
export function useInheritedFrom(): { from?: string } {
  const override = useContext(OriginOverrideContext);
  const searchFrom = useRouterState({
    select: (s) => (s.location.search as { from?: unknown }).from,
  });
  const from = override ?? searchFrom;
  return useMemo(() => (typeof from === "string" && isSafeOrigin(from) ? { from } : {}), [from]);
}

export interface ResolvedOrigin {
  href: string;
  label: string;
}

/** 把 `from` 解析成面包屑第一节: 地址校验不过或不是字符串时返回 null (面包屑保持原样). */
export function useResolvedOrigin(from: string | undefined): ResolvedOrigin | null {
  const { t } = useTranslation(["common", "nfoReviews"]);
  return useMemo(() => {
    if (from == null || !isSafeOrigin(from)) return null;
    let url: URL;
    try {
      url = new URL(from, "http://origin.invalid");
    } catch {
      return null;
    }
    const path = url.pathname;
    let best: { to: string; label: string } | null = null;
    for (const item of [...SIDEBAR_GROUPS.flatMap((group) => group.items), ...TAB_PAGES]) {
      const hit =
        item.to === "/" ? path === "/" : path === item.to || path.startsWith(`${item.to}/`);
      if (hit && (best == null || item.to.length > best.to.length)) {
        best = { to: item.to, label: t(item.labelKey) };
      }
    }
    let label = best?.label ?? t("common:detailOrigin.back");
    if (best?.to === "/nfo-reviews") {
      const tab = url.searchParams.get("tab") ?? "identity";
      if (isNfoTab(tab)) label = `${label} › ${t(NFO_TAB_KEYS[tab], { ns: "nfoReviews" })}`;
    }
    const tabKey = best == null ? undefined : pageTabKey(best.to, url.searchParams.get("tab"));
    if (tabKey != null) label = `${label} › ${t(tabKey)}`;
    return { href: `${path}${url.search}`, label };
  }, [from, t]);
}
