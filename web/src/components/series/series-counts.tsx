import { Badge, Group } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { SeriesCatalogCounts } from "@/client/types.gen";

/** 清单四类计数; 数量为 0 的「新」不显示, 其余三类始终显示便于对照. */
export function SeriesCounts({ counts }: { counts: SeriesCatalogCounts }) {
  const { t } = useTranslation("seriesGaps");
  return (
    <Group gap={6} wrap="wrap">
      <Badge variant="light" color="teal">
        {t("counts.owned", { count: counts.owned })}
      </Badge>
      <Badge variant="light" color="blue">
        {t("counts.metadata_only", { count: counts.metadata_only })}
      </Badge>
      <Badge variant="light" color="red">
        {t("counts.missing", { count: counts.missing })}
      </Badge>
      {counts.new > 0 && (
        <Badge variant="filled" color="yellow" autoContrast>
          {t("counts.new", { count: counts.new })}
        </Badge>
      )}
    </Group>
  );
}
