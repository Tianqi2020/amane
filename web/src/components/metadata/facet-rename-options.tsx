import { Checkbox, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

/** 改名框里的 NFO 同步说明与「同时按模板整理」勾选. */
export function FacetRenameOptions({
  reorganize,
  onReorganizeChange,
  showReorganize = true,
}: {
  reorganize: boolean;
  onReorganizeChange: (value: boolean) => void;
  /** 标签没有对应的整理模板占位符, 只显示 NFO 说明. */
  showReorganize?: boolean;
}) {
  const { t } = useTranslation("metadata");
  return (
    <Stack gap={4}>
      <Text size="xs" c="dimmed">
        {t("manage.syncNfoNote")}
      </Text>
      {showReorganize && (
        <>
          <Checkbox
            label={t("manage.reorganizeLabel")}
            checked={reorganize}
            onChange={(e) => onReorganizeChange(e.currentTarget.checked)}
          />
          <Text size="xs" c="dimmed">
            {t("manage.reorganizeWarning")}
          </Text>
        </>
      )}
    </Stack>
  );
}
