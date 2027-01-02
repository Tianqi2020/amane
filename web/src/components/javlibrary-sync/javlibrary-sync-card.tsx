import { Alert, Button, Group, Stack, Switch, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import {
  getConfigQueryKey,
  javlibraryDiffsQueryKey,
  javlibrarySyncStatusOptions,
  javlibrarySyncStatusQueryKey,
  listTasksQueryKey,
  readEmbyWatchedMutation,
  runJavlibrarySyncMutation,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

/** 最近一次运行的停止原因里要醒目显示的几种 (告警态). */
const ALERT_STOPS = new Set([
  "unreachable",
  "site_blocked",
  "too_many_failures",
  "write_unverified",
]);

/** 「订阅源」页「JavLibrary 同步」抽屉顶部 (由 javlibrary-sync-panel.tsx 放置): 总开关、立即同步、读 Emby 与当前状态. */
export function JavlibrarySyncCard() {
  const { t } = useTranslation(["settings", "common", "tasks"]);
  const queryClient = useQueryClient();
  // 运行中每 5 秒看一次进度, 平时 60 秒一次 (不在后台空转).
  const status = useQuery({
    ...javlibrarySyncStatusOptions(),
    refetchInterval: (query) => (query.state.data?.running ? 5_000 : 60_000),
  });
  const data = status.data;
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: javlibrarySyncStatusQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
  };
  // 任务跑完后差异跟着变.
  const finished = `${data?.last_run?.finished_at ?? ""}|${data?.last_emby?.finished_at ?? ""}`;
  useEffect(() => {
    void queryClient.invalidateQueries({ queryKey: javlibraryDiffsQueryKey() });
  }, [finished, queryClient]);
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: toneColor("danger"),
    });
  const toggle = useMutation({
    ...updateConfigMutation(),
    onSuccess: () => {
      refresh();
      void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
    },
    onError,
  });
  const run = useMutation({
    ...runJavlibrarySyncMutation(),
    onSuccess: () => {
      notifications.show({ color: toneColor("progress"), message: t("javlibrarySync.submitted") });
      refresh();
    },
    onError,
  });
  const emby = useMutation({
    ...readEmbyWatchedMutation(),
    onSuccess: () => {
      notifications.show({
        color: toneColor("progress"),
        message: t("javlibrarySync.embySubmitted"),
      });
      refresh();
    },
    onError,
  });
  const last = data?.last_run;
  const lastEmby = data?.last_emby;
  const stopped = last?.result?.stopped ?? undefined;
  return (
    <Stack gap="xs" mb="md">
      <Switch
        label={t("javlibrarySync.enabled.label")}
        description={t("javlibrarySync.enabled.description")}
        checked={data?.enabled ?? false}
        disabled={data === undefined || toggle.isPending || (data.write_locked && !data.enabled)}
        onChange={(event) =>
          toggle.mutate({ body: { javlibrary_sync: { enabled: event.currentTarget.checked } } })
        }
      />
      {data?.write_locked && (
        <Alert color={toneColor("warning")} title={t("javlibrarySync.writeLocked.title")}>
          {t("javlibrarySync.writeLocked.body")}
        </Alert>
      )}
      {data?.test_mode && (
        <Alert color={toneColor("progress")} title={t("javlibrarySync.testMode.title")}>
          {t("javlibrarySync.testMode.body")}
        </Alert>
      )}
      {stopped !== undefined && ALERT_STOPS.has(stopped) && (
        <Alert color={toneColor("danger")} variant="filled" title={t("javlibrarySync.alert.title")}>
          {t(`tasks:result.javlibrarySync.stopped.${stopped}` as never)}
        </Alert>
      )}
      <Group gap="xs">
        <Button
          size="xs"
          loading={run.isPending}
          disabled={data === undefined || !data.enabled || data.running}
          onClick={() => run.mutate({})}
        >
          {data?.held
            ? t("javlibrarySync.held")
            : data?.running
              ? t("javlibrarySync.running")
              : t("javlibrarySync.runNow")}
        </Button>
        <Button
          size="xs"
          variant="default"
          loading={emby.isPending}
          disabled={data === undefined || !data.emby_configured || data.running}
          onClick={() => emby.mutate({})}
        >
          {t("javlibrarySync.readEmby")}
        </Button>
      </Group>
      {data && (
        <Stack gap={2}>
          {!data.emby_configured && (
            <Text size="xs" c="dimmed">
              {t("javlibrarySync.embyOff")}
            </Text>
          )}
          <Text size="xs" c="dimmed">
            {data.diff_total === null
              ? t("javlibrarySync.countsRunning", {
                  pending: data.pending_total,
                  wanted: data.wanted_count,
                })
              : t("javlibrarySync.counts", {
                  diffs: data.diff_total,
                  pending: data.pending_total,
                  wanted: data.wanted_count,
                })}
          </Text>
          {last && (
            <Text size="xs" c={last.error ? toneColor("danger") : "dimmed"}>
              {last.error
                ? t("javlibrarySync.lastFailed", { error: last.error })
                : t("javlibrarySync.lastRun", {
                    status: t(`tasks:status.${last.status as "done"}`, {
                      defaultValue: last.status,
                    }),
                    added: last.result?.added ?? 0,
                    removed: last.result?.removed ?? 0,
                    failed: last.result?.failed ?? 0,
                  })}
            </Text>
          )}
          {lastEmby?.error && (
            <Text size="xs" c={toneColor("danger")}>
              {lastEmby.error}
            </Text>
          )}
          {lastEmby?.result?.emby_status === "ok" && (
            <Text size="xs" c="dimmed">
              {t("javlibrarySync.lastEmby", {
                watched: lastEmby.result.emby_watched ?? 0,
                unrecognized: lastEmby.result.emby_unrecognized ?? 0,
                removed: lastEmby.result.emby_removed ?? 0,
              })}
            </Text>
          )}
        </Stack>
      )}
    </Stack>
  );
}
