import { Alert, Button, Group, Stack, Switch, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  confirmDeletesMutation,
  getConfigQueryKey,
  javlibrarySyncStatusOptions,
  javlibrarySyncStatusQueryKey,
  listTasksQueryKey,
  runJavlibrarySyncMutation,
  setIncludeDeletedMutation,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 最近一次运行的停止原因里要醒目显示的几种 (告警态). */
const ALERT_STOPS = new Set([
  "unreachable",
  "site_blocked",
  "too_many_failures",
  "write_unverified",
  "delete_spike",
]);

/** 「下载」页「JavLibrary 同步」分页顶部 (由 javlibrary-sync-panel.tsx 放置; 设置页那一页只留指引): 总开关、删掉的片怎么处理、立即同步与当前状态. */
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
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const toggle = useMutation({
    ...updateConfigMutation(),
    onSuccess: () => {
      refresh();
      void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
    },
    onError,
  });
  const decide = useMutation({ ...setIncludeDeletedMutation(), onSuccess: refresh, onError });
  const confirmDeletes = useMutation({ ...confirmDeletesMutation(), onSuccess: refresh, onError });
  const run = useMutation({
    ...runJavlibrarySyncMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("javlibrarySync.submitted") });
      refresh();
    },
    onError,
  });
  // (fork) 一部都没删时没有要决定的事
  const undecided = data !== undefined && data.include_deleted === null && data.deleted_pending > 0;
  const last = data?.last_run;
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
        <Alert color="yellow" title={t("javlibrarySync.writeLocked.title")}>
          {t("javlibrarySync.writeLocked.body")}
        </Alert>
      )}
      {data?.test_mode && (
        <Alert color="blue" title={t("javlibrarySync.testMode.title")}>
          {t("javlibrarySync.testMode.body")}
        </Alert>
      )}
      {stopped !== undefined && ALERT_STOPS.has(stopped) && (
        <Alert color="red" variant="filled" title={t("javlibrarySync.alert.title")}>
          {t(`tasks:result.javlibrarySync.stopped.${stopped}` as never)}
        </Alert>
      )}
      {data !== undefined && data.delete_spike > 0 && (
        <Alert
          color="yellow"
          variant="filled"
          autoContrast
          title={t("javlibrarySync.deleteSpike.title")}
        >
          <Stack gap="xs">
            <Text size="sm">
              {t("javlibrarySync.deleteSpike.body", { count: data.delete_spike })}
            </Text>
            <Group>
              <Button
                size="xs"
                color="dark"
                loading={confirmDeletes.isPending}
                onClick={() => confirmDeletes.mutate({})}
              >
                {t("javlibrarySync.deleteSpike.confirm")}
              </Button>
            </Group>
          </Stack>
        </Alert>
      )}
      {undecided && (
        <Alert
          color="yellow"
          variant="filled"
          autoContrast
          title={t("javlibrarySync.undecided.title")}
        >
          {t("javlibrarySync.undecided.body", { count: data.deleted_pending })}
        </Alert>
      )}
      <Stack gap={4}>
        <Text size="sm" fw={500}>
          {t("javlibrarySync.includeDeleted.label")}
        </Text>
        <Text size="xs" c="dimmed">
          {t("javlibrarySync.includeDeleted.description")}
        </Text>
        <Group gap="xs">
          <Button
            size="xs"
            variant={data?.include_deleted === true ? "filled" : "default"}
            loading={decide.isPending && decide.variables?.body.value === true}
            disabled={decide.isPending}
            onClick={() => decide.mutate({ body: { value: true } })}
          >
            {t("javlibrarySync.includeDeleted.include")}
          </Button>
          <Button
            size="xs"
            variant={data?.include_deleted === false ? "filled" : "default"}
            loading={decide.isPending && decide.variables?.body.value === false}
            disabled={decide.isPending}
            onClick={() => decide.mutate({ body: { value: false } })}
          >
            {t("javlibrarySync.includeDeleted.exclude")}
          </Button>
        </Group>
      </Stack>
      <Group gap="xs">
        <Button
          size="xs"
          loading={run.isPending}
          disabled={data === undefined || !data.enabled || data.running}
          onClick={() => run.mutate({})}
        >
          {data?.running ? t("javlibrarySync.running") : t("javlibrarySync.runNow")}
        </Button>
      </Group>
      {data && (
        <Stack gap={2}>
          <Text size="xs" c="dimmed">
            {t("javlibrarySync.summary", {
              add: data.pending_add,
              remove: data.pending_remove,
              wanted: data.wanted_count,
            })}
          </Text>
          {data.include_deleted !== null && data.deleted_total > 0 && (
            <Text size="xs" c="dimmed">
              {t("javlibrarySync.deletedTotal", { count: data.deleted_total })}
            </Text>
          )}
          {last && (
            <Text size="xs" c={last.error ? "red" : "dimmed"}>
              {last.error
                ? t("javlibrarySync.lastFailed", { error: last.error })
                : t("javlibrarySync.lastRun", {
                    status: last.status,
                    added: last.result?.added ?? 0,
                    removed: last.result?.removed ?? 0,
                    failed: last.result?.failed ?? 0,
                  })}
            </Text>
          )}
        </Stack>
      )}
    </Stack>
  );
}
