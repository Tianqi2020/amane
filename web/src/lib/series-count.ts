// (fork) 系列部数: 有补全数据时写「N/X」, N 是片库里的部数, X 是系列补全页上的作品总数.
import { useCallback } from "react";
import { useTranslation } from "react-i18next";

/** 只要数字的地方 (表格列、标签括号). */
export function countRatio(count: number, total: number | null | undefined): string {
  return total ? `${count}/${total}` : String(count);
}

/** 带量词的地方: 「N/X 部」, 没有总数时「N 部」. */
export function useSeriesCountText() {
  const { t } = useTranslation("metadata");
  return useCallback(
    (count: number, total: number | null | undefined) =>
      total ? t("browse.countOfTotal", { count, total }) : t("browse.count", { count }),
    [t],
  );
}
