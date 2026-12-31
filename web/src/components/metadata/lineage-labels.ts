import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { toneColor, type StatusTone } from "@/lib/ui-colors";

export const BARRED_VERDICTS = new Set(["excluded", "held", "disputed"]);

// (fork) 没采用的结论不能和「采用」同色.
const VERDICT_TONES: Record<string, StatusTone> = {
  excluded: "danger",
  held: "danger",
  disputed: "danger",
  failed: "danger",
  demoted: "warning",
  stale: "warning",
  skipped: "neutral",
  missing: "neutral",
};

export function verdictColor(verdict: string): string {
  return toneColor(VERDICT_TONES[verdict] ?? "success");
}

/** 来源站判定与值来源类别的文案 (后端取值见 ``lineage.recorder.site_state`` / ``origin``); 未知取值原样显示. */
export function useLineageLabels() {
  const { t } = useTranslation("lineage");
  // 稳定引用: 取值函数进排序用的 useMemo 依赖, 不能每次渲染都变
  return useMemo(() => {
    const verdicts: Record<string, string> = {
      accepted: t("verdict.accepted"),
      excluded: t("verdict.excluded"),
      held: t("verdict.held"),
      disputed: t("verdict.disputed"),
      demoted: t("verdict.demoted"),
      released: t("verdict.released"),
      stale: t("verdict.stale"),
      failed: t("verdict.failed"),
      skipped: t("verdict.skipped"),
      missing: t("verdict.missing"),
    };
    const origins: Record<string, string> = {
      site: t("origin.site"),
      manual: t("origin.manual"),
      legacy_nfo: t("origin.legacy_nfo"),
      derived: t("origin.derived"),
      unsourced: t("origin.unsourced"),
      kept: t("origin.kept"),
      file: t("origin.file"),
    };
    return {
      verdict: (v: string) => verdicts[v] ?? v,
      origin: (o: string) => origins[o] ?? o,
    };
  }, [t]);
}
