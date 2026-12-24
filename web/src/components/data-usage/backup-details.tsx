// (fork) 数据库备份明细: 每份备份的去留与检查结果, 以及最近的清理记录.

import { Alert, Button, Loader, Stack, Table, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  confirmDatabaseBackupChangeMutation,
  confirmDatabaseBackupRecordsLostMutation,
  databaseBackupCleanupStatusOptions,
  databaseBackupCleanupStatusQueryKey,
  getDataUsageQueryKey,
  listDatabaseBackupsOptions,
  listDatabaseBackupsQueryKey,
  previewDatabaseBackupConfirmMutation,
} from "@/client/@tanstack/react-query.gen";
import type { BackupPin, BackupTrashItem, BackupWarning } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";

const NOWRAP = { whiteSpace: "nowrap" } as const;

/** 变少的常见原因查清过的表. */
const CAUSES = ["nfo_field_reviews", "actor_field_reviews", "actors~lost"] as const;

const formatTime = (value: string) => new Date(value).toLocaleString();

function WarningLines({ warnings }: { warnings: BackupWarning[] }) {
  const { t } = useTranslation("dataUsage");
  return warnings.map((warning) => (
    <Text
      key={`${warning.code}:${warning.target}:${warning.table}`}
      size="xs"
      c={toneColor("warning")}
    >
      {t(`backups.warnings.${warning.code}`, {
        target: warning.target,
        table: warning.table ? pinTableName(t, warning.table) : "",
        before: warning.before,
        after: warning.after,
        day: warning.at ? formatTime(warning.at) : "",
      })}
      {warning.recorded ? ` ${t("backups.recorded", { value: warning.recorded })}` : null}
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

/** 钉住记录丢了时, 用户看过明细后让清理继续. */
function ResumeButton() {
  const { t } = useTranslation("dataUsage");
  const queryClient = useQueryClient();
  const resume = useMutation({
    ...confirmDatabaseBackupRecordsLostMutation(),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() });
    },
  });
  return (
    <Button
      size="compact-xs"
      variant="light"
      loading={resume.isPending}
      onClick={() => resume.mutate({})}
    >
      {t("backups.resume")}
    </Button>
  );
}

/** 表名; `表#列` 是有值的行数, `表~lost` 是按条目比出的无故不见. */
function pinTableName(t: ReturnType<typeof useTranslation<"dataUsage">>["t"], key: string) {
  const [table, part] = key.split(/[#~]/);
  const name = t(`backups.tables.${table}`, { defaultValue: table });
  if (key.includes("~")) return t("backups.lostTable", { value: name });
  return part ? t("backups.filledTable", { table: name, column: part }) : name;
}

/** 钉住的那份上的「确认是正常变化」: 先列出变少的表和确认后会清掉哪几份, 再确认一次. */
function ConfirmButton({ name, pin }: { name: string; pin: BackupPin }) {
  const { t } = useTranslation("dataUsage");
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState(false);
  const seen = { name, at: pin.at, tables: pin.tables };
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: databaseBackupCleanupStatusQueryKey() });
  };
  // 页面上的信息过时 (409) 时刷新列表, 让用户重新看过再确认.
  const preview = useMutation({ ...previewDatabaseBackupConfirmMutation(), onError: refresh });
  const confirm = useMutation({
    ...confirmDatabaseBackupChangeMutation(),
    onSuccess: () => {
      setOpened(false);
      refresh();
    },
    onError: refresh,
  });
  const error = preview.error ?? confirm.error;
  const data = preview.data;
  return (
    <>
      <Button
        size="compact-xs"
        variant="light"
        onClick={() => {
          confirm.reset();
          setOpened(true);
          preview.mutate({ body: seen });
        }}
      >
        {t("backups.confirm")}
      </Button>
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("backups.confirmTitle")}
        size="simple"
        stickyFooter={false}
        submitting={confirm.isPending}
        submitDisabled={!data}
        submitColor={toneColor("danger")}
        submitLabel={t("backups.confirm")}
        cancelLabel={t("confirm.cancel")}
        onSubmit={() => confirm.mutate({ body: seen })}
      >
        <Stack gap="xs">
          {pin.tables.map((row) => (
            <Text key={row.table} size="sm">
              {t("backups.confirmTable", {
                table: pinTableName(t, row.table),
                before: row.before,
                after: row.after,
              })}
            </Text>
          ))}
          {CAUSES.filter((cause) => pin.tables.some((row) => row.table === cause)).map((cause) => (
            <Text key={`cause-${cause}`} size="xs" c="dimmed">
              {t(`backups.cause.${cause}`)}
            </Text>
          ))}
          {pin.items?.length ? (
            <Text size="xs">{t("backups.lostItems", { value: pin.items.join(", ") })}</Text>
          ) : null}
          {preview.isPending ? <Loader size="sm" /> : null}
          {data ? (
            <>
              <Text size="sm" fw={600}>
                {t("backups.confirmWouldDelete", { value: data.would_delete.length })}
              </Text>
              {data.would_delete.map((item) => (
                <Text key={item} size="xs" ff="monospace">
                  {item}
                </Text>
              ))}
              <Text size="xs" c="dimmed">
                {t(data.auto_enabled ? "backups.confirmLater" : "backups.confirmAutoOff")}
              </Text>
            </>
          ) : null}
          {error ? (
            <Text size="sm" c={toneColor("danger")}>
              {extractErrorMessage(error, t("backups.confirmFailed"))}
            </Text>
          ) : null}
        </Stack>
      </FormModal>
    </>
  );
}

/** 回收文件夹: 放在哪、什么时候真删; 占用另算. */
function TrashList({ items }: { items: BackupTrashItem[] }) {
  const { t } = useTranslation("dataUsage");
  if (items.length === 0) return null;
  const size = items.reduce((total, item) => total + item.size_bytes, 0);
  return (
    <Stack gap={4} data-testid="backup-trash">
      <Text size="sm" fw={600}>
        {t("backups.trash", { value: items.length, size: formatFileSize(size) })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("backups.trashNote")}
      </Text>
      {items.map((item) => (
        <Text key={item.path} size="xs" c="dimmed">
          {t("backups.trashItem", {
            path: item.path,
            file: item.file,
            size: formatFileSize(item.size_bytes),
            time: formatTime(item.purge_at),
          })}
        </Text>
      ))}
    </Stack>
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
      <Text size="xs" c="dimmed">
        {t("backups.lossOnly")}
      </Text>
      {data.warnings.some((warning) => warning.code === "pins_lost") ? <ResumeButton /> : null}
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
                    {entry.pin ? <ConfirmButton name={entry.name} pin={entry.pin} /> : null}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <TrashList items={data.trash} />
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
