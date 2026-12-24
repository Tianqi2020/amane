import { Alert, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";

interface TaskWarningItem {
  step: string;
  subject?: string;
  reason: string;
  count?: number;
}

/** (fork) 「完成但有问题」: 任务做完了, 但某些步骤没做成 (步骤、对象、原因、次数). */
export function TaskWarnings({ detail }: { detail: object }) {
  const { t } = useTranslation("tasks");
  const items = (detail as { warnings?: TaskWarningItem[] }).warnings ?? [];
  if (items.length === 0) return null;
  return (
    <Alert
      color="yellow"
      variant="light"
      icon={<IconAlertTriangle size={16} />}
      title={t("warnings.title")}
    >
      <Stack gap={2}>
        {items.map((item) => (
          <Text key={`${item.step}|${item.subject ?? ""}|${item.reason}`} size="xs">
            {t("warnings.item", {
              step: item.step,
              subject: item.subject || "-",
              reason: item.reason,
              times: item.count ?? 1, // 不叫 count: i18next 会当成复数键
            })}
          </Text>
        ))}
      </Stack>
    </Alert>
  );
}
