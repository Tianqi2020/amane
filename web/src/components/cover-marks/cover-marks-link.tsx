// (fork) 海报墙标题旁直达「设置 › 封面标记」.
import { useTranslation } from "react-i18next";
import { SettingsLink } from "@/components/common/settings-link";

export function CoverMarksLink() {
  const { t } = useTranslation("coverMarks");
  return <SettingsLink section="cover_marks" label={t("open")} />;
}
