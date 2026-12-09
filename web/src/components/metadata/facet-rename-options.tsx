import { Checkbox, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { getConfigOptions } from "@/client/@tanstack/react-query.gen";

/** 改名框里的 NFO 同步说明与「同时按模板整理」勾选; 设置里关了 NFO 同步时不显示. */
export function FacetRenameOptions({
  reorganize,
  onReorganizeChange,
}: {
  reorganize: boolean;
  onReorganizeChange: (value: boolean) => void;
}) {
  const { t } = useTranslation("metadata");
  const { data: config } = useQuery(getConfigOptions());
  // 关了「同步 NFO」后改名与合并都不会改 NFO, 也不会按模板整理: 不显示说明与勾选.
  if (config?.facet_dedup?.sync_nfo === false) return null;
  return (
    <Stack gap={4}>
      <Text size="xs" c="dimmed">
        {t("manage.syncNfoNote")}
      </Text>
      <Checkbox
        label={t("manage.reorganizeLabel")}
        checked={reorganize}
        onChange={(e) => onReorganizeChange(e.currentTarget.checked)}
      />
      <Text size="xs" c="dimmed">
        {t("manage.reorganizeWarning")}
      </Text>
    </Stack>
  );
}
