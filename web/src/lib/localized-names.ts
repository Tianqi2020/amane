/**
 * 名称中文版 (fork): 界面上演员 / 系列 / 片商 / 厂牌名与片名按设置显示中文版、原名或两者.
 *
 * 中文版只用于显示; 链接、筛选、搜索参数一律仍用原名. 演员等四种一次取齐 (`/localized-names/map`),
 * 片名多, 按卡片逐个要, 同一轮渲染里要的合并成一次 `/lookup`.
 */
import { useQuery, type QueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import {
  localizedNameMapOptions,
  localizedNameMapQueryKey,
  localizedNameStatsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { lookupLocalizedNames } from "@/client/sdk.gen";
import type {
  FacetKind,
  LocalizedNameItem,
  NameDisplay,
  NameKind,
  NameZhConfig,
} from "@/client/types.gen";
import { useConfig } from "@/hooks/use-config";

/** 一次取齐的四种; 片名另取. */
export type MapNameKind = Exclude<NameKind, "title">;

/** 分类种类里有中文版的四种; 导演、标签等没有. */
export function nameKindOfFacet(kind: FacetKind): MapNameKind | null {
  switch (kind) {
    case "actor":
    case "series":
    case "studio":
    case "publisher":
      return kind;
    default:
      return null;
  }
}

export interface ShownName {
  /** 按显示设置拼好的文字. */
  text: string;
  original: string;
  /** 可用的中文版; 没有、机翻失败或与原名相同时为 null. */
  zh: string | null;
  /** 中文版来自机翻 (界面标「机翻」). */
  machine: boolean;
  item: LocalizedNameItem | null;
}

/** 按显示方式拼名字: 双显示写成「中文（原名）」, 只中文时没有中文版退回原名. */
export function shownName(
  original: string,
  item: LocalizedNameItem | null | undefined,
  display: NameDisplay,
): ShownName {
  const value = item?.status === "ok" ? item.value?.trim() : "";
  const zh = value && value !== original ? value : null;
  const machine = zh != null && item?.origin === "machine";
  const base = { original, zh, machine, item: item ?? null };
  if (zh == null || display === "original") return { ...base, text: original };
  if (display === "zh") return { ...base, text: zh };
  return { ...base, text: `${zh}（${original}）` };
}

interface NameZhState {
  cfg: NameZhConfig | undefined;
  enabled: boolean;
  /** 演员 / 系列 / 片商 / 厂牌的显示方式; 未启用时为 original. */
  names: NameDisplay;
  /** 片名的显示方式; 未启用时为 original. */
  title: NameDisplay;
}

export function useNameZhSettings(): NameZhState {
  const { data } = useConfig();
  const cfg = data?.name_zh;
  const enabled = cfg?.enabled ?? false;
  return {
    cfg,
    enabled,
    names: enabled ? (cfg?.display_names ?? "dual") : "original",
    title: enabled ? (cfg?.display_title ?? "original") : "original",
  };
}

const MAP_STALE_MS = 5 * 60_000;

/** 四种名字的中文版表; 未启用或只显示原名时不发请求. */
export function useLocalizedNameMap() {
  const settings = useNameZhSettings();
  const query = useQuery({
    ...localizedNameMapOptions(),
    enabled: settings.enabled,
    staleTime: MAP_STALE_MS,
  });
  return { settings, map: query.data };
}

/** 取「原名 → 显示文字」的函数; 不在四种里的种类原样返回. */
export function useShownNames() {
  const { settings, map } = useLocalizedNameMap();
  const display = settings.names;
  const items = map?.items;
  return useCallback(
    (kind: MapNameKind | null, original: string): ShownName =>
      shownName(original, kind ? items?.[kind]?.[original] : null, kind ? display : "original"),
    [items, display],
  );
}

// 同一轮渲染里各处要的片名攒起来一起查; 每次最多 500 个 (接口上限).
const LOOKUP_LIMIT = 500;
const titleWaiters = new Map<string, Array<(item: LocalizedNameItem | null) => void>>();
let titleFlush: ReturnType<typeof setTimeout> | null = null;

async function flushTitles(): Promise<void> {
  titleFlush = null;
  const batch = [...titleWaiters.entries()];
  titleWaiters.clear();
  for (let start = 0; start < batch.length; start += LOOKUP_LIMIT) {
    const chunk = batch.slice(start, start + LOOKUP_LIMIT);
    let found: Record<string, LocalizedNameItem> = {};
    try {
      const { data } = await lookupLocalizedNames({
        body: { kind: "title", names: chunk.map(([name]) => name) },
        throwOnError: true,
      });
      found = data.items?.title ?? {};
    } catch {
      // 查不到就显示原名; 下一次 staleTime 过后会再查.
    }
    for (const [name, waiters] of chunk) {
      for (const resolve of waiters) resolve(found[name] ?? null);
    }
  }
}

function lookupTitle(title: string): Promise<LocalizedNameItem | null> {
  return new Promise((resolve) => {
    const waiters = titleWaiters.get(title);
    if (waiters) waiters.push(resolve);
    else titleWaiters.set(title, [resolve]);
    titleFlush ??= setTimeout(() => void flushTitles(), 0);
  });
}

const TITLE_QUERY_ROOT = "localized-title";

/** 一个片名按设置显示; 默认只显示原名, 此时不发请求. */
export function useShownTitle(title: string | null | undefined): ShownName {
  const settings = useNameZhSettings();
  const original = title ?? "";
  const wanted = settings.title !== "original" && original !== "";
  const query = useQuery({
    queryKey: [TITLE_QUERY_ROOT, settings.cfg?.target ?? "", original],
    queryFn: () => lookupTitle(original),
    enabled: wanted,
    staleTime: MAP_STALE_MS,
  });
  return shownName(original, wanted ? query.data : null, settings.title);
}

/** 只查一个片名的中文版 (编辑框用), 不看显示设置. */
export function useTitleItem(title: string, enabled: boolean) {
  const settings = useNameZhSettings();
  return useQuery({
    queryKey: [TITLE_QUERY_ROOT, settings.cfg?.target ?? "", title],
    queryFn: () => lookupTitle(title),
    enabled: enabled && settings.enabled && title !== "",
    staleTime: MAP_STALE_MS,
  });
}

/** 手动改名或重新生成后刷新各处显示. */
export function invalidateLocalizedNames(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: localizedNameMapQueryKey() });
  void queryClient.invalidateQueries({ queryKey: localizedNameStatsQueryKey() });
  void queryClient.invalidateQueries({ queryKey: [TITLE_QUERY_ROOT] });
}
