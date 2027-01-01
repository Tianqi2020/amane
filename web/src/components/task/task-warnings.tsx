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
  /** 有 code 的按界面语言显示, 没有的直接显示 step / reason. */
  code?: string;
  params?: Record<string, string>;
}

type ImageKind = "cover" | "poster" | "stills";
type ImageCause = "network" | "http" | "gone" | "broken" | "rejected" | "unknown";

/** (fork) 「完成但有问题」: 任务做完了, 但某些步骤没做成 (步骤、对象、原因、次数). */
export function TaskWarnings({ detail }: { detail: object }) {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const redo = useMutation({
    ...redoFailedItemsMutation(),
    onSuccess: () => {
      notifications.show({ message: t("warnings.redoSubmitted"), color: "blue" });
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
  const textOf = (item: TaskWarningItem) => {
    if (item.code === "empty_root")
      return { step: t("warnings.emptyRoot.step"), reason: t("warnings.emptyRoot.reason") };
    if (item.code === "cancel_too_late")
      return { step: t("warnings.cancelTooLate.step"), reason: t("warnings.cancelTooLate.reason") };
    if (item.code !== "image_missing") return { step: item.step, reason: item.reason };
    const { kind, cause, site, status, count } = item.params ?? {};
    const why = t(`warnings.imageCause.${cause as ImageCause}`, { site, status });
    return {
      step: t(`warnings.imageStep.${kind as ImageKind}`),
      reason:
        kind === "stills"
          ? t("warnings.imageCause.stillsCount", { reason: why, number: count })
          : why,
    };
  };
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
            {t(item.subject ? "warnings.item" : "warnings.itemNoSubject", {
              ...textOf(item),
              subject: item.subject,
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
