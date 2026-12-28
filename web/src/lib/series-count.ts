// (fork) 系列部数: 有补全数据时写「N/X」, X 是补全页上的正片总数, N 是其中拥有的 (限定版与正片合算 1); 没有时写片库里的部数.
import { useCallback } from "react";
import { useTranslation } from "react-i18next";

/** 只要数字的地方 (表格列、标签括号). */
export function countRatio(
  count: number,
  owned: number | null | undefined,
  total: number | null | undefined,
): string {
  return total ? `${owned ?? 0}/${total}` : String(count);
}

/** 带量词的地方: 「N/X 部」, 没有总数时「N 部」(片库里的部数). */
export function useSeriesCountText() {
  const { t } = useTranslation("metadata");
  return useCallback(
    (count: number, owned: number | null | undefined, total: number | null | undefined) =>
      total ? t("browse.countOfTotal", { count: owned ?? 0, total }) : t("browse.count", { count }),
    [t],
  );
}
