import type {
  DataUsageItem,
  DataUsageLevel,
  DataUsageLocation,
  DataUsageResponse,
} from "@/client/types.gen";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { toneColor } from "@/lib/ui-colors";

export type UsageView = "location" | "type";

/** 级别徽标颜色: 成功 = 放心清, 警告 = 需重新下载, 危险 = 会丢数据, 中性 = 不可清. */
export const LEVEL_COLOR = exhaustiveRecord<DataUsageLevel>()({
  safe: toneColor("success"),
  redownload: toneColor("warning"),
  lossy: toneColor("danger"),
  protected: toneColor("neutral"),
});

/** 类型视角下组的排列顺序: 越安全越靠前. */
const LEVEL_ORDER: readonly DataUsageLevel[] = ["safe", "redownload", "lossy", "protected"];

export interface UsageGroup {
  /** 稳定标识: 位置视角是 location, 类型视角是 type. */
  id: string;
  items: DataUsageItem[];
  /** 位置视角下对应的位置汇总 (类型视角为空). */
  location?: DataUsageLocation;
}

export function sumBytes(items: readonly DataUsageItem[]): number {
  return items.reduce((sum, item) => sum + item.size_bytes, 0);
}

export function groupByLocation(
  items: readonly DataUsageItem[],
  locations: readonly DataUsageLocation[],
): UsageGroup[] {
  return locations.map((location) => ({
    id: location.location,
    location,
    items: items.filter((item) => item.location === location.location),
  }));
}

export function groupByType(items: readonly DataUsageItem[]): UsageGroup[] {
  const byType = new Map<string, DataUsageItem[]>();
  for (const item of items) {
    const bucket = byType.get(item.type);
    if (bucket) bucket.push(item);
    else byType.set(item.type, [item]);
  }
  return [...byType.entries()]
    .map(([id, group]) => ({ id, items: group }))
    .toSorted((a, b) => {
      const levelA = LEVEL_ORDER.indexOf(a.items[0]?.level ?? "protected");
      const levelB = LEVEL_ORDER.indexOf(b.items[0]?.level ?? "protected");
      return levelA - levelB || sumBytes(b.items) - sumBytes(a.items);
    });
}

/** 条目此刻能否被勾选: 协议级可清, 且没有被「有任务在执行」挡住. */
export function isSelectable(item: DataUsageItem, runningTasks: number): boolean {
  return item.clearable && !(item.needs_idle_worker === true && runningTasks > 0);
}

/** 数据目录的结果比带媒体库的那份新时: 目录部分用新的, 媒体库部分沿用上次统计的. */
export function withLibraryResults(
  fresh: DataUsageResponse,
  older: DataUsageResponse,
): DataUsageResponse {
  const known = new Set(fresh.locations.map((where) => where.location));
  return {
    ...fresh,
    libraries_included: older.libraries_included,
    locations: [...fresh.locations, ...older.locations.filter((w) => !known.has(w.location))],
    items: [...fresh.items, ...older.items.filter((item) => !known.has(item.location))],
  };
}
