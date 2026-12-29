import type { DiffCategory, MarkFlags } from "@/client/types.gen";

/** 类别固定顺序 (和后端一致). */
export const DIFF_CATEGORIES: readonly DiffCategory[] = [
  "owned_local_only",
  "owned_cloud_only",
  "watched_local_only",
  "watched_cloud_only",
  "wanted_cloud_only",
  "wanted_local_only",
  "wanted_cloud_owned",
];

export function markKeys(marks: MarkFlags): ("owned" | "watched" | "wanted" | "none")[] {
  const keys = (["owned", "watched", "wanted"] as const).filter((key) => marks[key]);
  return keys.length > 0 ? keys : ["none"];
}
