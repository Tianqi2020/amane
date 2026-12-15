import { Alert, Button, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconHandStop } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getTaskWorkerOptions,
  getTaskWorkerQueryKey,
  listTasksOptions,
  releaseTaskTypesMutation,
} from "@/client/@tanstack/react-query.gen";
import type { TaskType } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskQueries, invalidateTaskGroupQueries } from "@/lib/connection";

/** 任务页顶部提示: worker.held_types 里的类型不被认领; 放行须经确认 (整理会动文件). */
export function HeldBanner() {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const { data: worker } = useQuery(getTaskWorkerOptions());
  const held = worker?.held_types ?? [];

  const label = (type: TaskType) => t(`tasks:filters.${type}`, { defaultValue: type });

  const mutation = useMutation({
    ...releaseTaskTypesMutation(),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: getTaskWorkerQueryKey() });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err) => {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    },
  });

  if (held.length === 0) return null;

  const release = async () => {
    // 点击时现数各类型排队中的任务数, 确认框里写明将开始多少个.
    const counts = await Promise.all(
      held.map(async (type) => {
        const res = await queryClient.fetchQuery({
          ...listTasksOptions({ query: { status: ["queued"], type: [type], limit: 1 } }),
          staleTime: 0,
        });
        return { type, count: res.total };
      }),
    );
    const organize = counts.find((c) => c.type === "organize")?.count ?? 0;
    const lines = counts.map((c) => `${label(c.type)}: ${c.count}`).join(", ");
    const ok = await confirm({
      title: t("held.confirmTitle"),
      message:
        (organize > 0 ? t("held.confirmOrganize", { count: organize }) + " " : "") +
        t("held.confirmCounts", { lines }),
      confirmLabel: t("held.release"),
    });
    if (!ok) return;
    mutation.mutate({ body: { types: held } });
  };

  return (
    <Alert color="yellow" icon={<IconHandStop size={16} />} mb="sm">
      <Group justify="space-between" wrap="nowrap">
        <Text size="sm" style={{ minWidth: 0 }}>
          {t("held.message", { types: held.map(label).join(", ") })}
        </Text>
        {/* (fork) 窄屏按钮不被压缩, 避免「放行」被截成「放1」. */}
        <Button
          size="xs"
          variant="light"
          style={{ flexShrink: 0, whiteSpace: "nowrap" }}
          loading={mutation.isPending}
          onClick={() => void release()}
        >
          {t("held.release")}
        </Button>
      </Group>
    </Alert>
  );
}
