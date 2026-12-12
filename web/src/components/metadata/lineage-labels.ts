import { useTranslation } from "react-i18next";

export const BARRED_VERDICTS = new Set(["excluded", "held", "disputed"]);

/** 来源站判定与值来源类别的文案 (后端取值见 ``lineage.recorder.site_state`` / ``origin``); 未知取值原样显示. */
export function useLineageLabels() {
  const { t } = useTranslation("lineage");
  const verdicts: Record<string, string> = {
    accepted: t("verdict.accepted"),
    excluded: t("verdict.excluded"),
    held: t("verdict.held"),
    disputed: t("verdict.disputed"),
    demoted: t("verdict.demoted"),
    released: t("verdict.released"),
    stale: t("verdict.stale"),
    failed: t("verdict.failed"),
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
}
