import { Badge, Group, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

/** (fork) 没有简介的演员: 后端按库里的资料与作品整理的说明, 注明不是网站原文. */
export function ActorOverviewSummary({ text }: { text: string }) {
  const { t } = useTranslation("metadata");
  return (
    <Stack gap={6}>
      <Text size="sm">{text}</Text>
      <Group gap="xs" wrap="nowrap" align="flex-start">
        <Badge size="xs" variant="light" color="gray" style={{ flexShrink: 0 }}>
          {t("browse.overviewSummary.badge")}
        </Badge>
        <Text size="xs" c="dimmed">
          {t("browse.overviewSummary.note")}
        </Text>
      </Group>
    </Stack>
  );
}
