import { Alert, Button, Group, Stack, Switch, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getConfigQueryKey,
  javlibrarySyncStatusOptions,
  javlibrarySyncStatusQueryKey,
  listTasksQueryKey,
  runJavlibrarySyncMutation,
  setIncludeDeletedMutation,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 设置页「JavLibrary 同步」顶部: 总开关、删掉的片怎么处理、立即同步与当前状态. */
export function JavlibrarySyncCard() {
  const { t } = useTranslation(["settings", "common"]);
  const queryClient = useQueryClient();
  const status = useQuery({ ...javlibrarySyncStatusOptions(), refetchInterval: 5_000 });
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
  const run = useMutation({
    ...runJavlibrarySyncMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("javlibrarySync.submitted") });
      refresh();
    },
    onError,
  });
  const undecided = data !== undefined && data.include_deleted === null;
  const last = data?.last_run;
  return (
    <Stack gap="xs" mb="md">
      <Switch
        label={t("javlibrarySync.enabled.label")}
        description={t("javlibrarySync.enabled.description")}
        checked={data?.enabled ?? false}
        disabled={data === undefined || toggle.isPending}
        onChange={(event) =>
          toggle.mutate({ body: { javlibrary_sync: { enabled: event.currentTarget.checked } } })
        }
      />
      {undecided && (
        <Alert color="orange" variant="filled" title={t("javlibrarySync.undecided.title")}>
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
          {data.login_circuit_open && (
            <Text size="xs" c="red">
              {t("javlibrarySync.loginLost")}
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
