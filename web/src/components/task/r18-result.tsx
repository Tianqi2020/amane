// (fork) R18 导入 / 退回上一版的结果
import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { TaskResult } from "@/lib/task/display";

export function R18ImportCounts({
  result,
  failed,
}: {
  result: Extract<TaskResult, { type: "r18_import" }>;
  failed: boolean;
}) {
  const { t } = useTranslation("tasks");
  const checked = result.checked ?? 0;
  const lost = result.lost_numbers ?? [];
  return (
    <Stack gap={4}>
      {!failed && result.status ? (
        <Text size="sm">{t(`r18Result.${result.status}`, { date: result.dump_date ?? "?" })}</Text>
      ) : null}
      {checked > 0 ? (
        <Text size="sm">
          {t("r18Result.compare", {
            checked,
            found: (result.unchanged ?? 0) + (result.changed ?? 0),
            changed: result.changed ?? 0,
            newly: result.newly ?? 0,
            lost: result.lost ?? 0,
            bothMissing: result.both_missing ?? 0,
          })}
        </Text>
      ) : null}
      {lost.length > 0 ? (
        <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
          {t("r18Result.lostList", { value: lost.join(", ") })}
        </Text>
      ) : null}
      {result.affected_file ? (
        <Text size="xs" c="dimmed">
          {t("r18Result.file", { value: result.affected_file })}
        </Text>
      ) : null}
    </Stack>
  );
}

export function R18RollbackNote({
  result,
}: {
  result: Extract<TaskResult, { type: "r18_rollback" }>;
}) {
  const { t } = useTranslation("tasks");
  return <Text size="sm">{t("r18Result.restored", { date: result.dump_date ?? "?" })}</Text>;
}
