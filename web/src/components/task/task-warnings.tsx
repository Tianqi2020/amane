import { Alert, Button, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { redoFailedItemsMutation } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { invalidateTaskGroupQueries, invalidateTaskQueries } from "@/lib/connection";

interface TaskWarningItem {
  step: string;
  subject?: string;
  reason: string;
  count?: number;
}

/** (fork) 「完成但有问题」: 任务做完了, 但某些步骤没做成 (步骤、对象、原因、次数). */
export function TaskWarnings({ detail }: { detail: object }) {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const redo = useMutation({
    ...redoFailedItemsMutation(),
    onSuccess: () => {
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const task = detail as { id?: number; redo_available?: boolean; retried_by?: number | null };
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
        {task.redo_available && task.retried_by == null && task.id != null ? (
          <Button
            size="xs"
            variant="light"
            color="yellow"
            w="fit-content"
            leftSection={<IconRefresh size={14} />}
            loading={redo.isPending}
            onClick={() => redo.mutate({ path: { task_id: task.id as number } })}
          >
            {t("warnings.redoFailed")}
          </Button>
        ) : null}
      </Stack>
    </Alert>
  );
}
