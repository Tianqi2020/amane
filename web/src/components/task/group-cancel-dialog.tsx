/** (fork) 按请求取消: 按任务类型勾选这次请求里还没做完的部分, 一次取消 (`/tasks/batch` 的 `group_id`). */
import { Checkbox, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { batchTasksMutation } from "@/client/@tanstack/react-query.gen";
import type { TaskGroupItem, TaskType } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { invalidateTaskGroupQueries, invalidateTaskQueries } from "@/lib/connection";
import { notificationColor } from "@/lib/ui-colors";

export function GroupCancelDialog({
  group,
  opened,
  onClose,
}: {
  group: TaskGroupItem;
  opened: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  // 记「取消勾选」的类型: 弹窗开着时组里新冒出的类型 (刚派生的后继) 默认算在内.
  const [unchecked, setUnchecked] = useState<ReadonlySet<TaskType>>(() => new Set());
  const active = group.active_types ?? [];
  const selected = active.filter((row) => !unchecked.has(row.type));
  const wholeGroup = selected.length === active.length;
  const count = selected.reduce((n, row) => n + (row.queued ?? 0) + (row.running ?? 0), 0);
  const running = selected.reduce((n, row) => n + (row.running ?? 0), 0);

  const mutation = useMutation({
    ...batchTasksMutation(),
    onSuccess: (res) => {
      notifications.show({
        message: t("batch.cancel", { count: res.affected ?? 0 }),
        color: notificationColor("success"),
      });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
      onClose();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });

  function toggle(type: TaskType) {
    setUnchecked((prev) => {
      const next = new Set(prev);
      if (next.has(type)) next.delete(type);
      else next.add(type);
      return next;
    });
  }

  function submit() {
    // 全勾 = 整个请求 (不带类型, 连同之后才派生的后继); 部分勾 = 只取消这些类型.
    mutation.mutate({
      body: wholeGroup
        ? { action: "cancel", group_id: group.id }
        : { action: "cancel", group_id: group.id, type: selected.map((row) => row.type) },
    });
  }

  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      size="simple"
      title={t("groupCancel.title")}
      onSubmit={submit}
      submitting={mutation.isPending}
      submitDisabled={count === 0}
      submitLabel={t("groupCancel.submit", { count })}
      cancelLabel={t("groupCancel.close")}
      submitColor="yellow"
      onExitTransitionEnd={() => setUnchecked(new Set())}
    >
      <Stack gap="sm">
        <Text size="sm">{t("groupCancel.message")}</Text>
        {active.length === 0 ? (
          <Text size="sm" c="dimmed">
            {t("groupCancel.nothing")}
          </Text>
        ) : (
          <Stack gap={6}>
            {active.map((row) => (
              <Checkbox
                key={row.type}
                checked={!unchecked.has(row.type)}
                onChange={() => toggle(row.type)}
                label={t("groupCancel.typeRow", {
                  type: t(`filters.${row.type}`),
                  queued: row.queued ?? 0,
                  running: row.running ?? 0,
                })}
              />
            ))}
          </Stack>
        )}
        {running > 0 ? (
          <Text size="xs" c="dimmed">
            {t("groupCancel.runningHint", { count: running })}
          </Text>
        ) : null}
      </Stack>
    </FormModal>
  );
}
