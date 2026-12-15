import type { MediaFileStatus } from "@/client/types.gen";
import { assertNever } from "@/lib/exhaustive";

/**
 * 状态语义到颜色的唯一映射 (fork). 新增状态色一律经此处, 不在组件里直写颜色名.
 * grape / violet 只用于实体识别色 (演员、系列等), 不表达状态, 不在此登记.
 */
export type StatusTone = "success" | "progress" | "warning" | "danger" | "neutral" | "test";

export const TONE_COLOR: Record<StatusTone, string> = {
  success: "teal",
  progress: "blue",
  warning: "yellow",
  danger: "red",
  neutral: "gray",
  test: "orange",
};

export function toneColor(tone: StatusTone): string {
  return TONE_COLOR[tone];
}

/** 媒体文件状态 (媒体库表格与片库详情的关联文件共用). */
export function mediaFileStatusTone(status: MediaFileStatus): StatusTone {
  switch (status) {
    case "scraped":
      return "success";
    case "failed":
      return "danger";
    case "skip":
      return "neutral";
    case "pending":
      return "warning";
    default:
      return assertNever(status, "MediaFileStatus");
  }
}

export function mediaFileStatusColor(status: MediaFileStatus): string {
  return toneColor(mediaFileStatusTone(status));
}

/**
 * 通知类别: `submitted` 只用于「已提交, 后台处理中」, 与完成的 `success` 区分.
 */
export type NotificationKind = "success" | "submitted" | "info" | "warning" | "error";

export function notificationColor(kind: NotificationKind): string {
  switch (kind) {
    case "success":
      return toneColor("success");
    case "submitted":
    case "info":
      return toneColor("progress");
    case "warning":
      return toneColor("warning");
    case "error":
      return toneColor("danger");
    default:
      return assertNever(kind, "NotificationKind");
  }
}
