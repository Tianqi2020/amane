// (fork) 按用户设置算好的封面标记. 结果按设置的引用缓存, 一墙卡片只算一次.
import { useComputedColorScheme } from "@mantine/core";
import type { CoverSurface } from "@/lib/cover-marks/registry";
import { NO_OVERRIDES, type ResolvedMark, resolveMarks } from "@/lib/cover-marks/resolve";
import { useConfig } from "@/hooks/use-config";

export function useCoverMarks(surface: CoverSurface): readonly ResolvedMark[] {
  const { data } = useConfig();
  const scheme = useComputedColorScheme("dark");
  return resolveMarks(surface, data?.ui?.cover_marks ?? NO_OVERRIDES, scheme);
}
