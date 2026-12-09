import type { MetadataDiscardBatchItem, MetadataListItem } from "@/client/types.gen";

/** 批量弃置只需要列表条目的这几个字段; 详情页之外的入口 (片库网格 / 表格) 共用. */
export type DiscardCandidate = Pick<
  MetadataListItem,
  "id" | "number" | "title" | "file_count" | "discarded_at"
>;

export type DiscardSkip = "already_discarded" | "no_files";

/** 与后端逐部校验一致: 已弃置、没有挂载视频文件的影片弃置不了, 对话框里默认跳过. */
export function discardSkipOf(item: DiscardCandidate): DiscardSkip | null {
  if (item.discarded_at) return "already_discarded";
  if ((item.file_count ?? 0) === 0) return "no_files";
  return null;
}

export interface DiscardOverride {
  reasons?: string[];
  comment?: string;
}

export function cleanReasons(reasons: readonly string[]): string[] {
  return [...new Set(reasons.map((reason) => reason.trim()).filter(Boolean))];
}

/**
 * 组装批量弃置请求体: 可弃置且未被取消勾选的影片, 各自用单独设置的原因 / 评价, 没设的用统一的.
 * 单独设置里缺省的一项回落到统一值 (而不是空), 这样用户只改原因时评价仍沿用统一的.
 */
export function buildDiscardItems(
  items: readonly DiscardCandidate[],
  shared: { reasons: readonly string[]; comment: string },
  overrides: Readonly<Record<number, DiscardOverride | undefined>>,
  excluded: ReadonlySet<number>,
): MetadataDiscardBatchItem[] {
  return items
    .filter((item) => discardSkipOf(item) === null && !excluded.has(item.id))
    .map((item) => {
      const override = overrides[item.id];
      return {
        metadata_id: item.id,
        reasons: cleanReasons(override?.reasons ?? shared.reasons),
        comment: (override?.comment ?? shared.comment).trim(),
      };
    });
}

/** 撤销只对已弃置的影片有意义. */
export function restorableIds(items: readonly DiscardCandidate[]): number[] {
  return items.filter((item) => item.discarded_at).map((item) => item.id);
}
