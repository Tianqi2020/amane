import { useTranslation } from "react-i18next";
import type { DataUsageItem } from "@/client/types.gen";

/** 数据管理页的名称与说明: 后端只给 type / location 代码, 文案在这里翻译. */
export function useUsageLabels() {
  const { t } = useTranslation("dataUsage");
  return {
    typeName: (type: DataUsageItem["type"]) => t(`types.${type}.name`),
    typeNote: (type: DataUsageItem["type"]) => t(`types.${type}.note`),
    levelName: (level: DataUsageItem["level"]) => t(`levels.${level}`),
    locationName: (item: Pick<DataUsageItem, "location" | "location_label">) => {
      if (item.location === "data_dir") return t("locations.data_dir");
      if (item.location === "log_dir") return t("locations.log_dir");
      return item.location_label || t("locations.libraryFallback");
    },
  };
}
