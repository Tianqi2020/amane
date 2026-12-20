import type { ConnectionItem } from "@/client/types.gen";
import { type StatusTone, toneColor } from "@/lib/ui-colors";

export type ConnectionLevel = ConnectionItem["level"];

const LEVEL_TONE: Record<ConnectionLevel, StatusTone> = {
  ok: "success",
  warn: "warning",
  error: "danger",
  off: "neutral",
};

export function levelColor(level: ConnectionLevel): string {
  return toneColor(LEVEL_TONE[level]);
}

/** unix 秒 → 本地时间文案; 空值给空串. */
export function formatStamp(seconds: number | null | undefined): string {
  return seconds == null ? "" : new Date(seconds * 1000).toLocaleString();
}

/** unix 秒 → 本地日期. */
export function formatDate(seconds: number | null | undefined): string {
  return seconds == null ? "" : new Date(seconds * 1000).toLocaleDateString();
}

/** ISO 时间串 (后端 params 里的 imported_at) → 本地日期; 无法解析时原样返回. */
export function formatIsoDate(value: string | undefined): string {
  if (!value) return "";
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? value : new Date(parsed).toLocaleDateString();
}

/** Cookie 到期还剩几天 (向下取整, 已过期为 0). */
export function daysLeft(seconds: number, now = Date.now()): number {
  return Math.max(0, Math.floor((seconds * 1000 - now) / 86_400_000));
}

/** 「去设置」按钮的落点: 设置页的 section 与块锚点. */
export function settingsTarget(item: ConnectionItem): { section: string; block?: string } {
  switch (item.name) {
    case "llm":
      return { section: "llm" };
    case "r18dev":
      return { section: "sites", block: "r18" };
    case "media_server":
      return { section: "media_server" };
    case "x999x":
      return { section: "forum" };
    case "dmm_affiliate":
      return { section: "actor_scraping" };
    default:
      return { section: "sites" };
  }
}
