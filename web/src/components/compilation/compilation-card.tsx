import { Badge, Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  compilationStatusOptions,
  compilationStatusQueryKey,
  listTasksOptions,
  listTasksQueryKey,
  syncCompilationsMutation,
} from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { extractErrorMessage } from "@/lib/api-error";
import { COMPILATION_KINDS } from "@/lib/exhaustive-maps";
import { formatRelativeTime } from "@/lib/format-relative-time";

/** 设置页「合集识别」顶部: 识别出的部数与「立即重算」. */
export function CompilationCard() {
  const { t, i18n } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const status = useQuery({ ...compilationStatusOptions(), refetchInterval: 10_000 });
  const latest = useQuery({
    ...listTasksOptions({ query: { type: ["compilation_sync"], limit: 1 } }),
    // (fork) 只在有任务在跑时快查, 否则和状态查询同频.
    refetchInterval: (query) => {
      const current = query.state.data?.items[0]?.status;
      return current === "queued" || current === "running" ? 3_000 : 10_000;
    },
  });
  const latestStatus = latest.data?.items[0]?.status;
  const running = latestStatus === "queued" || latestStatus === "running";
  const sync = useMutation({
    ...syncCompilationsMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("compilation.card.submitted") });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
      void queryClient.invalidateQueries({ queryKey: compilationStatusQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const data = status.data;
  return (
    <Stack gap="xs" mb="md">
      <Group gap="xs">
        <Button
          size="sm"
          variant="default"
          leftSection={<IconRefresh size={16} />}
          loading={sync.isPending}
          disabled={running || data?.enabled === false}
          onClick={() => sync.mutate({})}
        >
          {running ? t("compilation.card.running") : t("compilation.card.now")}
        </Button>
        {data != null &&
          COMPILATION_KINDS.map((kind) => (
            <Badge key={kind} size="sm" variant="light" color="violet">
              {t(`compilation.kinds.${kind}`)} {data.kinds[kind] ?? 0}
            </Badge>
          ))}
      </Group>
      {status.error && <QueryError error={status.error} onRetry={() => void status.refetch()} />}
      {data != null && (
        <Text size="xs" c="dimmed">
          {t("compilation.card.status", {
            works: data.works,
            pending: data.pending,
            last:
              data.last_run != null
                ? formatRelativeTime(data.last_run, i18n.language, t("detail.commentJustNow"))
                : t("compilation.card.never"),
          })}
        </Text>
      )}
    </Stack>
  );
}
