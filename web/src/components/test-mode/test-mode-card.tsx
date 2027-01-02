import { Alert, Badge, Button, Group, List, Loader, Paper, Stack, Text } from "@mantine/core";
import { IconAlertCircle, IconArrowBackUp, IconTrash } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  clearTestModeResiduesMutation,
  commitTestModeMutation,
  getTestModeQueryKey,
  undoTestModeMutation,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useTestModeStatus } from "@/hooks/use-test-mode";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

/** 设置页「测试模式」一节顶部的状态与操作卡片: 全部还原 / 保留改动并清空记录. */
export function TestModeCard() {
  const { t } = useTranslation("settings");
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useTestModeStatus();
  const statusKey = getTestModeQueryKey();
  const [orphans, setOrphans] = useState<string[]>([]);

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
  const clearResiduesMutation = useAppMutation({
    mutationOptions: clearTestModeResiduesMutation(),
    invalidates: [statusKey],
    successToast: t("testMode.residuesCleared"),
  });

  if (isLoading) return <Loader size="sm" />;
  if (error || !data) {
    return (
      <Alert icon={<IconAlertCircle size={18} />} color={toneColor("danger")} variant="light">
        {extractErrorMessage(error, t("testMode.loadError"))}
      </Alert>
    );
  }

  const empty = data.entries === 0;
  const busy =
    data.undo_running ||
    undoMutation.isPending ||
    commitMutation.isPending ||
    clearResiduesMutation.isPending;
  const residues = data.residues ?? [];
  const residueBytes = residues.reduce((sum, r) => sum + r.bytes, 0);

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
    if (ok) undoMutation.mutate({ body: { through_seq: data?.through_seq ?? 0 } });
  }

  async function handleCommit() {
    const through = data?.through_seq ?? 0;
    const ok = await confirm({
      title: t("testMode.commitConfirmTitle"),
      message: t("testMode.commitConfirmBody", { value: data?.entries ?? 0 }),
      confirmLabel: t("testMode.commit"),
      danger: true,
    });
    if (ok) {
      commitMutation.mutate(
        { body: { through_seq: through } },
        {
          onSuccess: (result) => setOrphans(result.orphans ?? []),
          onError: () => void queryClient.invalidateQueries({ queryKey: statusKey }),
        },
      );
    }
  }

  async function handleClearResidues() {
    const paths = residues.map((r) => r.path);
    const ok = await confirm({
      title: t("testMode.residuesConfirmTitle"),
      message: t("testMode.residuesConfirmBody", {
        value: residues.length,
        size: formatFileSize(residueBytes),
      }),
      confirmLabel: t("testMode.clearResidues"),
      danger: true,
    });
    if (ok) clearResiduesMutation.mutate({ body: { paths } });
  }

  return (
    <Paper withBorder p="md" mb="md" id="test-mode-card">
      <Stack gap="sm">
        <Group gap="xs">
          <Text fw={600}>{t("testMode.cardTitle")}</Text>
          <Badge color={data.enabled ? toneColor("test") : toneColor("neutral")} variant="light">
            {data.enabled ? t("testMode.stateOn") : t("testMode.stateOff")}
          </Badge>
          {data.undo_running ? (
            <Badge color={toneColor("progress")} variant="light" leftSection={<Loader size={10} />}>
              {t(data.undo_held ? "testMode.undoHeld" : "testMode.undoRunning")}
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
        {orphans.length > 0 ? (
          <Alert
            icon={<IconAlertCircle size={18} />}
            color={toneColor("test")}
            variant="light"
            withCloseButton
            onClose={() => setOrphans([])}
            title={t("testMode.orphansTitle")}
          >
            <Text size="sm">{t("testMode.orphansBody")}</Text>
            <List size="sm" spacing={2} mt={4}>
              {orphans.map((path) => (
                <List.Item key={path}>
                  <Text size="sm" ff="monospace" style={{ wordBreak: "break-all" }}>
                    {path}
                  </Text>
                </List.Item>
              ))}
            </List>
          </Alert>
        ) : null}
        {residues.length > 0 ? (
          <Alert
            icon={<IconAlertCircle size={18} />}
            color={toneColor("warning")}
            variant="light"
            title={t("testMode.residuesTitle")}
          >
            <Text size="sm">
              {t("testMode.residuesBody", {
                value: residues.length,
                size: formatFileSize(residueBytes),
              })}
            </Text>
            <List size="sm" spacing={2} mt={4}>
              {residues.map((r) => (
                <List.Item key={r.path}>
                  <Text size="sm" ff="monospace" style={{ wordBreak: "break-all" }}>
                    {r.path} ({formatFileSize(r.bytes)})
                  </Text>
                </List.Item>
              ))}
            </List>
            <Button
              mt="xs"
              size="xs"
              color={toneColor("danger")}
              variant="light"
              disabled={busy}
              loading={clearResiduesMutation.isPending}
              onClick={() => void handleClearResidues()}
            >
              {t("testMode.clearResidues")}
            </Button>
          </Alert>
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
            color={toneColor("danger")}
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
