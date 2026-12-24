// (fork) 数据库备份明细: 每份备份的去留与检查结果, 以及最近的清理记录.

import { Alert, Button, Loader, Stack, Table, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  confirmDatabaseBackupChangeMutation,
  databaseBackupCleanupStatusOptions,
  databaseBackupCleanupStatusQueryKey,
  getDataUsageQueryKey,
  listDatabaseBackupsOptions,
  listDatabaseBackupsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { BackupWarning } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

const NOWRAP = { whiteSpace: "nowrap" } as const;

const formatTime = (value: string) => new Date(value).toLocaleString();

function WarningLines({ warnings }: { warnings: BackupWarning[] }) {
  const { t } = useTranslation("dataUsage");
  const tableName = (table: string) =>
    table ? t(`backups.tables.${table}`, { defaultValue: table }) : "";
  return warnings.map((warning) => (
    <Text
      key={`${warning.code}:${warning.target}:${warning.table}`}
      size="xs"
      c={toneColor("warning")}
    >
      {t(`backups.warnings.${warning.code}`, {
        target: warning.target,
        table: tableName(warning.table ?? ""),
        before: warning.before,
        after: warning.after,
        day: warning.at ? formatTime(warning.at) : "",
      })}
    </Text>
  ));
}

/** 后台清理的状态: 进行中时轮询, 结束后刷新占用与明细; 最近一次的结果和提醒不用展开就看得到. */
export function BackupRunStatus() {
  const { t } = useTranslation("dataUsage");
  const queryClient = useQueryClient();
  const { data } = useQuery({
    ...databaseBackupCleanupStatusOptions(),
    refetchInterval: (query) => (query.state.data?.running ? 2000 : false),
  });
  const running = data?.running ?? false;
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) {
      void queryClient.invalidateQueries({ queryKey: getDataUsageQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() });
    }
    wasRunning.current = running;
  }, [running, queryClient]);

  if (running) {
    return (
      <Alert color={toneColor("progress")} variant="light" icon={<Loader size={16} />}>
        {t("backups.running")}
      </Alert>
    );
  }
  if (!data) return null;
  const last = data.last_run;
  const warnings = last?.warnings ?? [];
  const skipped = last?.skipped;
  const done = Boolean(last && !skipped && last.manual);
  if (data.auto_enabled && !skipped && !done && warnings.length === 0) return null;
  const tone = skipped ? "danger" : warnings.length > 0 || !done ? "warning" : "success";
  return (
    <Alert color={toneColor(tone)} variant="light" data-testid="backup-run-status">
      <Stack gap={4}>
        {data.auto_enabled ? null : <Text size="sm">{t("backups.disabled")}</Text>}
        {skipped ? (
          <Text size="sm">
            {t("backups.failed")}:{" "}
            {t(`backups.skipped.${skipped as "failed"}`, { detail: last?.detail ?? "" })}
          </Text>
        ) : null}
        {done && last ? (
          <Text size="sm">
            {t("backups.done", { value: last.deleted, size: formatFileSize(last.freed_bytes) })}
          </Text>
        ) : null}
        <WarningLines warnings={warnings} />
      </Stack>
    </Alert>
  );
}

/** 清除确认框里的备份明细: 按保留规则实际会删几份、留几份. */
export function BackupClearNote() {
  const { t } = useTranslation("dataUsage");
  const { data } = useQuery(listDatabaseBackupsOptions());
  if (!data) return <Loader size="sm" />;
  const dropped = data.entries.filter((entry) => !entry.keep);
  const size = dropped.reduce((total, entry) => total + entry.size_bytes, 0);
  return (
    <Stack gap={4}>
      <Text size="sm">
        {t("backups.clearPlan", {
          value: dropped.length,
          size: formatFileSize(size),
          keep: data.entries.length - dropped.length,
        })}
      </Text>
      {data.entries.some((entry) => !entry.checked) ? (
        <Text size="xs" c="dimmed">
          {t("backups.clearUnchecked")}
        </Text>
      ) : null}
    </Stack>
  );
}

/** 钉住的那份上的「确认是正常变化」. */
function ConfirmButton({ name }: { name: string }) {
  const { t } = useTranslation("dataUsage");
  const queryClient = useQueryClient();
  const confirm = useMutation({
    ...confirmDatabaseBackupChangeMutation(),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: databaseBackupCleanupStatusQueryKey() });
    },
  });
  return (
    <>
      <Button
        size="compact-xs"
        variant="light"
        loading={confirm.isPending}
        onClick={() => confirm.mutate({ body: { name } })}
      >
        {t("backups.confirm")}
      </Button>
      {confirm.error ? (
        <Text size="xs" c={toneColor("danger")}>
          {extractErrorMessage(confirm.error, t("backups.confirmFailed"))}
        </Text>
      ) : null}
    </>
  );
}

export function BackupDetails() {
  const { t } = useTranslation("dataUsage");
  const { data, error } = useQuery(listDatabaseBackupsOptions());

  if (error) {
    return (
      <Alert color={toneColor("danger")} variant="light">
        {extractErrorMessage(error, t("backups.loadError"))}
      </Alert>
    );
  }
  if (!data) return <Loader size="sm" />;

  return (
    <Stack gap="xs" data-testid="backup-details">
      {data.auto_enabled ? null : (
        <Text size="xs" c={toneColor("warning")}>
          {t("backups.disabled")}
        </Text>
      )}
      <WarningLines warnings={data.warnings} />
      {data.entries.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("backups.empty")}
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={640} mah={420} type="native">
          <Table verticalSpacing={4}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("backups.columns.database")}</Table.Th>
                <Table.Th>{t("backups.columns.time")}</Table.Th>
                <Table.Th ta="right">{t("backups.columns.size")}</Table.Th>
                <Table.Th>{t("backups.columns.why")}</Table.Th>
                <Table.Th>{t("backups.columns.checked")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {data.entries.map((entry) => (
                <Table.Tr key={entry.name}>
                  <Table.Td>
                    <Text size="xs">{entry.database}</Text>
                    <Text size="xs" c="dimmed" ff="monospace">
                      {entry.name}
                    </Text>
                  </Table.Td>
                  <Table.Td style={NOWRAP}>
                    <Text size="xs">{formatTime(entry.created_at)}</Text>
                  </Table.Td>
                  <Table.Td ta="right" style={NOWRAP}>
                    <Text size="xs">{formatFileSize(entry.size_bytes)}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" c={entry.keep ? undefined : "dimmed"}>
                      {entry.drop_reason
                        ? t(`backups.drop.${entry.drop_reason}`)
                        : entry.reasons.map((reason) => t(`backups.reasons.${reason}`)).join(" / ")}
                    </Text>
                  </Table.Td>
                  <Table.Td style={NOWRAP}>
                    <Text size="xs">{t(`backups.checked.${entry.checked ?? "none"}`)}</Text>
                    {entry.verdict && entry.verdict !== "good" ? (
                      <Text size="xs" c={toneColor("warning")}>
                        {t(`backups.verdict.${entry.verdict}`)}
                      </Text>
                    ) : null}
                    {entry.pinned ? <ConfirmButton name={entry.name} /> : null}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <Text size="sm" fw={600}>
        {t("backups.recent")}
      </Text>
      {data.recent.length === 0 ? (
        <Text size="xs" c="dimmed">
          {t("backups.noRecent")}
        </Text>
      ) : (
        data.recent.map((record) => (
          <Text key={`${record.time}:${record.file}`} size="xs" c="dimmed">
            {record.deleted ? "" : t("backups.notDeleted")}
            {formatTime(record.time)} · {record.file} · {formatFileSize(record.size_bytes)} ·{" "}
            {t(`backups.dropped.${record.reason}`)}
          </Text>
        ))
      )}
    </Stack>
  );
}
