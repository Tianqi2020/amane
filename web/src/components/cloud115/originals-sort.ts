// (fork) 「原版核实」表能排序的列.
import type { Cloud115OriginalSortField } from "@/client/types.gen";
import { useUrlSort } from "@/lib/url-state";

const SORT_FIELDS = [
  "number",
  "status",
  "folder",
  "size",
  "video",
  "updated_at",
  "sha1",
  "key",
] as const satisfies readonly Cloud115OriginalSortField[];

export const useOriginalsSort = () => useUrlSort(SORT_FIELDS);
