import { Alert, Badge, Button, Group, List, Loader, Paper, Stack, Text } from "@mantine/core";
import { IconAlertCircle, IconArrowBackUp, IconTrash } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  commitTestModeMutation,
  getTestModeQueryKey,
  undoTestModeMutation,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useTestModeStatus } from "@/hooks/use-test-mode";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";

/** 设置页「测试模式」一节顶部的状态与操作卡片: 全部还原 / 保留改动并清空记录. */
export function TestModeCard() {
  const { t } = useTranslation("settings");
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useTestModeStatus();
  const statusKey = getTestModeQueryKey();

  const undoMutation = useAppMutation({
    mutationOptions: undoTestModeMutation(),
    invalidates: [statusKey],
    successToast: t("testMode.undoSubmitted"),
    onSuccess: () => void navigate({ to: "/tasks", search: { type: ["test_mode_undo"], page: 1 } }),
  });
  const commitMutation = useAppMutation({
    mutationOptions: commitTestModeMutation(),
    invalidates: [statusKey],
    successToast: t("testMode.commitDone"),
  });

  if (isLoading) return <Loader size="sm" />;
  if (error || !data) {
    return (
      <Alert icon={<IconAlertCircle size={18} />} color="red" variant="light">
        {extractErrorMessage(error, t("testMode.loadError"))}
      </Alert>
    );
  }

  const empty = data.entries === 0;
  const busy = data.undo_running || undoMutation.isPending || commitMutation.isPending;

  async function handleUndo() {
    const ok = await confirm({
      title: t("testMode.undoConfirmTitle"),
      message: (
        <Stack gap={4}>
          <Text size="sm">{t("testMode.undoConfirmBody", { value: data?.entries ?? 0 })}</Text>
          <Text size="sm" c="dimmed">
            {t("testMode.undoConfirmNote")}
          </Text>
        </Stack>
      ),
      confirmLabel: t("testMode.undoAll"),
      danger: false,
    });
    if (ok) undoMutation.mutate({});
  }

  async function handleCommit() {
    const ok = await confirm({
      title: t("testMode.commitConfirmTitle"),
      message: t("testMode.commitConfirmBody", { value: data?.entries ?? 0 }),
      confirmLabel: t("testMode.commit"),
      danger: true,
    });
    if (ok) {
      commitMutation.mutate(
        {},
        {
          onError: () => void queryClient.invalidateQueries({ queryKey: statusKey }),
        },
      );
    }
  }

  return (
    <Paper withBorder p="md" mb="md" id="test-mode-card">
      <Stack gap="sm">
        <Group gap="xs">
          <Text fw={600}>{t("testMode.cardTitle")}</Text>
          <Badge color={data.enabled ? "orange" : "gray"} variant="light">
            {data.enabled ? t("testMode.stateOn") : t("testMode.stateOff")}
          </Badge>
          {data.undo_running ? (
            <Badge color="blue" variant="light" leftSection={<Loader size={10} />}>
              {t("testMode.undoRunning")}
            </Badge>
          ) : null}
        </Group>
        {!data.enabled && !empty ? (
          <Text size="sm" c="dimmed">
            {t("testMode.disabledWithEntries")}
          </Text>
        ) : null}
        <Text size="sm">
          {t("testMode.summary", { value: data.entries, size: formatFileSize(data.storage_bytes) })}
        </Text>
        {data.libraries.length > 1 ? (
          <List size="sm" c="dimmed" spacing={2}>
            {data.libraries.map((lib) => (
              <List.Item key={lib.library_id ?? "none"}>
                {t("testMode.libraryRow", {
                  name: lib.library_name ?? t("testMode.unknownLibrary"),
                  value: lib.entries,
                })}
              </List.Item>
            ))}
          </List>
        ) : null}
        <Group gap="sm">
          <Button
            leftSection={<IconArrowBackUp size={16} />}
            disabled={empty || busy}
            loading={undoMutation.isPending}
            onClick={() => void handleUndo()}
          >
            {t("testMode.undoAll")}
          </Button>
          <Button
            color="red"
            variant="light"
            leftSection={<IconTrash size={16} />}
            disabled={empty || busy}
            loading={commitMutation.isPending}
            onClick={() => void handleCommit()}
          >
            {t("testMode.commit")}
          </Button>
        </Group>
      </Stack>
    </Paper>
  );
}
