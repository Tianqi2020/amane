// (fork) 数据库备份明细: 每份备份的去留与检查结果, 以及最近的清理记录.

import { Alert, Loader, Stack, Table, Text } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  databaseBackupCleanupStatusOptions,
  getDataUsageQueryKey,
  listDatabaseBackupsOptions,
  listDatabaseBackupsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

const NOWRAP = { whiteSpace: "nowrap" } as const;

const formatTime = (value: string) => new Date(value).toLocaleString();

/** 后台清理的状态: 进行中时轮询, 结束后刷新占用与明细; 手动清理的结果留在这里. */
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
  const last = data?.last_manual;
  if (!last) return null;
  return (
    <Alert color={toneColor(last.skipped ? "danger" : "success")} variant="light">
      <Stack gap={4}>
        <Text size="sm">
          {last.skipped
            ? t("backups.failed")
            : t("backups.done", { value: last.deleted, size: formatFileSize(last.freed_bytes) })}
        </Text>
        {last.warnings.map((warning) => (
          <Text key={`${warning.code}:${warning.target}`} size="xs" c={toneColor("warning")}>
            {t(`backups.warnings.${warning.code}`, { target: warning.target })}
          </Text>
        ))}
      </Stack>
    </Alert>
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
      {data.warnings.map((warning) => (
        <Text key={`${warning.code}:${warning.target}`} size="xs" c={toneColor("warning")}>
          {t(`backups.warnings.${warning.code}`, { target: warning.target })}
        </Text>
      ))}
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
                  <Table.Td maw={260}>
                    <Text size="xs">{t(`backups.checked.${entry.checked ?? "none"}`)}</Text>
                    {entry.short_tables.length > 0 ? (
                      <Text size="xs" c={toneColor("warning")}>
                        {t("backups.shortTables", { tables: entry.short_tables.join(", ") })}
                      </Text>
                    ) : null}
                    {entry.missing_tables.length > 0 ? (
                      <Text size="xs" c="dimmed">
                        {t("backups.missingTables", { tables: entry.missing_tables.join(", ") })}
                      </Text>
                    ) : null}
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
            {formatTime(record.time)} · {record.file} · {formatFileSize(record.size_bytes)} ·{" "}
            {t(`backups.dropped.${record.reason}`)}
          </Text>
        ))
      )}
    </Stack>
  );
}
