import { Badge, Tooltip } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { toneColor } from "@/lib/ui-colors";

/**
 * (fork, 12-21 系列门槛) 「未成系列」小标记: 系列在库里只有 1 部时, 分类页照常列出它, 只是 NFO 不写系列、整理按单集处理;
 * 有第 2 部才算系列. 悬浮说明写「1 部, 未成系列」.
 */
export function InactiveSeriesBadge({ inactive }: { inactive?: boolean }) {
  const { t } = useTranslation("metadata");
  if (!inactive) return null;
  return (
    <Tooltip label={t("browse.inactiveSeriesHint")} multiline maw={260} withArrow>
      <Badge variant="light" size="sm" color={toneColor("neutral")} ml={6}>
        {t("browse.inactiveSeries")}
      </Badge>
    </Tooltip>
  );
}
