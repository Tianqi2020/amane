import { Badge, Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  listTasksOptions,
  listTasksQueryKey,
  performerFlagStatusOptions,
  performerFlagStatusQueryKey,
  syncPerformerFlagMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 设置页「变性/伪娘类演员标记」顶部: 名单来源状态与「立即同步」. */
export function PerformerFlagCard() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const status = useQuery({ ...performerFlagStatusOptions(), refetchInterval: 10_000 });
  const latest = useQuery({
    ...listTasksOptions({ query: { type: ["performer_flag_sync"], limit: 1 } }),
    refetchInterval: 3_000,
  });
  const latestTask = latest.data?.items[0];
  const running = latestTask?.status === "queued" || latestTask?.status === "running";
  const sync = useMutation({
    ...syncPerformerFlagMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("performerFlag.sync.submitted") });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
      void queryClient.invalidateQueries({ queryKey: performerFlagStatusQueryKey() });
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
          size="xs"
          loading={sync.isPending}
          disabled={running || data?.enabled === false}
          onClick={() => sync.mutate({})}
        >
          {running ? t("performerFlag.sync.running") : t("performerFlag.sync.now")}
        </Button>
        {Object.entries(data?.movie_flags ?? {}).map(([level, count]) => (
          <Badge key={level} variant="light" color="yellow">
            {t(`performerFlag.levels.${level as "confirmed" | "suspected" | "name_only"}`)} {count}
          </Badge>
        ))}
      </Group>
      {(data?.sources ?? []).map((source) => (
        <Text key={source.source} size="xs" c="dimmed">
          {t("performerFlag.sync.source", {
            source: t(`performerFlag.sources.${source.source as "av_somurie" | "nhpedia"}`),
            actors: source.actors,
            works: source.works,
            last: source.last_success_at
              ? new Date(source.last_success_at).toLocaleString()
              : t("performerFlag.sync.never"),
          })}
        </Text>
      ))}
    </Stack>
  );
}
