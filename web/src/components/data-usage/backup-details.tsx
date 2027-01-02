// (fork) 数据库备份明细: 每份备份的去留与检查结果, 以及最近的清理记录.

import { Alert, Button, Checkbox, Group, Loader, Stack, Table, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  confirmDatabaseBackupChangeMutation,
  databaseBackupCleanupStatusOptions,
  databaseBackupCleanupStatusQueryKey,
  dismissDatabaseBackupNoticeMutation,
  dismissMissingDatabaseBackupsMutation,
  getDataUsageQueryKey,
  listDatabaseBackupsOptions,
  listDatabaseBackupsQueryKey,
  previewDatabaseBackupConfirmMutation,
  previewDatabaseBackupSealedMutation,
  removeDatabaseBackupSealedMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  BackupPin,
  BackupSealedItem,
  BackupTrashItem,
  BackupUnique,
  BackupWarning,
} from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { QueryError } from "@/components/common/query-error";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { needGigabytes } from "@/lib/backup-need";

const NOWRAP = { whiteSpace: "nowrap" } as const;

/** 长路径在窄屏上要能折行. */
const WRAP = { wordBreak: "break-all", minWidth: 0 } as const;

const REFUSALS = ["busy", "changed", "disk_full", "write_failed"] as const;

/** 变少的常见原因查清过的表. */
const CAUSES = ["nfo_field_reviews", "actor_field_reviews", "actors~lost"] as const;

// (fork) 这两种提醒的 ``after`` 是至少要占的字节数; 旧记录里是 0, 不显示这半句
const NEEDS: readonly string[] = ["over_limit", "main_over"];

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
      {NEEDS.includes(warning.code) && warning.after
        ? ` ${t("backups.need", { need: needGigabytes(warning.after) })}`
        : null}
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
  if (!data?.cleanup_enabled) return null;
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
            {t(`backups.skipped.${skipped as "failed"}`, {
              detail: last?.detail ?? "",
              defaultValue: skipped,
            })}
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

/** (fork, Q619) 每天备份的最近结果: 和自动清理开不开无关, 一直显示. */
export function DailyBackupStatus() {
  const { t } = useTranslation("dataUsage");
  const { data } = useQuery(databaseBackupCleanupStatusOptions());
  if (data?.daily_problem) {
    return (
      <Alert color={toneColor("danger")} variant="light" data-testid="daily-backup-status">
        <Text size="sm">{t("backups.dailyFailed", { detail: data.daily_problem })}</Text>
      </Alert>
    );
  }
  if (!data?.daily_last_at) return null;
  return (
    <Text size="xs" c="dimmed" data-testid="daily-backup-status">
      {t("backups.dailyLast", { time: formatTime(data.daily_last_at) })}
    </Text>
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

/** (fork) 接口拒绝时回的是代号 (busy / changed / disk_full / write_failed), 换成说明. */
function refusal(
  t: ReturnType<typeof useTranslation<"dataUsage">>["t"],
  error: unknown,
  fallback: string,
) {
  const detail = extractErrorMessage(error, fallback);
  // 批量移走到一半失败: 代号后面带「:已经移走几份」
  const [head, moved] = detail.split(":");
  const code = REFUSALS.find((item) => item === head);
  if (!code) return detail;
  const reason = t(`backups.refused.${code}`);
  return moved ? t("backups.refused.partly", { value: Number(moved), reason }) : reason;
}

/** 表名; `表#列` 是有值的行数, `表~lost` 是按条目比出的无故不见. */
function pinTableName(t: ReturnType<typeof useTranslation<"dataUsage">>["t"], key: string) {
  if (key === "marker~unreadable") return t("backups.markerUnreadable");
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
        error={confirm.error ? refusal(t, confirm.error, t("backups.confirmFailed")) : undefined}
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
          {preview.error ? (
            <QueryError
              error={refusal(t, preview.error, t("backups.confirmFailed"))}
              onRetry={() => preview.mutate({ body: seen })}
            />
          ) : null}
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
        </Stack>
      </FormModal>
    </>
  );
}

function useBackupRefresh() {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: databaseBackupCleanupStatusQueryKey() });
  };
}

/** 「知道了」(刚封存过) 与「不用再找」(钉住、封存的那份找不到了, 认了之后那个库恢复清理). */
function DismissLines({ warnings }: { warnings: BackupWarning[] }) {
  const { t } = useTranslation("dataUsage");
  const refresh = useBackupRefresh();
  const dismiss = useMutation({ ...dismissDatabaseBackupNoticeMutation(), onSettled: refresh });
  const dismissAll = useMutation({
    ...dismissMissingDatabaseBackupsMutation(),
    onSettled: refresh,
  });
  const missing = warnings
    .filter((warning) => warning.code === "sealed_missing")
    .map((warning) => warning.target);
  const error = dismiss.error ?? dismissAll.error;
  // 认了之后那个库恢复自动清理, 可能删掉它的旧备份: 先问.
  const askForget = (title: string, message: string, go: () => void) => {
    void confirm({ title, message, confirmLabel: title }).then((ok) => {
      if (ok) go();
    });
  };
  return (
    <>
      {warnings
        .filter((warning) => ["sealed", "pin_missing", "sealed_missing"].includes(warning.code))
        .map((warning) => (
          <Group key={`${warning.code}:${warning.target}`} gap="xs" wrap="nowrap">
            <Button
              size="compact-xs"
              variant="light"
              style={{ flexShrink: 0 }}
              loading={
                dismiss.isPending &&
                dismiss.variables?.body.name === (warning.code === "sealed" ? null : warning.target)
              }
              onClick={() => {
                const go = () => {
                  dismissAll.reset();
                  dismiss.mutate({
                    body: { name: warning.code === "sealed" ? null : warning.target },
                  });
                };
                if (warning.code === "sealed") go();
                else
                  askForget(
                    t("backups.sealed.forget"),
                    t("backups.sealed.forgetConfirm", { name: warning.target }),
                    go,
                  );
              }}
            >
              {t(warning.code === "sealed" ? "backups.sealed.seen" : "backups.sealed.forget")}
            </Button>
            {warning.code === "sealed" ? null : (
              <Text size="xs" c="dimmed" ff="monospace" style={WRAP}>
                {warning.target}
              </Text>
            )}
          </Group>
        ))}
      {missing.length > 1 ? (
        <Group gap="xs">
          <Button
            size="compact-xs"
            variant="light"
            loading={dismissAll.isPending}
            onClick={() =>
              askForget(
                t("backups.sealed.forgetAll", { value: missing.length }),
                t("backups.sealed.forgetConfirm", { name: missing.join(", ") }),
                () => {
                  dismiss.reset();
                  dismissAll.mutate({ body: { names: missing } });
                },
              )
            }
          >
            {t("backups.sealed.forgetAll", { value: missing.length })}
          </Button>
        </Group>
      ) : null}
      {error ? (
        <Text size="xs" c={toneColor("danger")}>
          {refusal(t, error, t("backups.sealed.forgetFailed"))}
        </Text>
      ) : null}
    </>
  );
}

/** 这一份里有、别的备份没有的; 核不出来就写核不出来. */
function UniqueContents({ data }: { data: BackupUnique }) {
  const { t } = useTranslation("dataUsage");
  const name = (table: string) => pinTableName(t, table);
  return (
    <Stack gap={4}>
      {data.entries.map((row) => (
        <Text key={row.table} size="sm">
          {t("backups.sealed.onlyEntries", {
            table: name(row.table),
            value: row.count,
            samples: row.samples.join(", "),
          })}
        </Text>
      ))}
      {data.more_rows.map((row) => (
        <Text key={row.table} size="xs">
          {t("backups.sealed.moreRows", {
            table: name(row.table),
            rows: row.rows,
            others: row.others,
          })}
        </Text>
      ))}
      {data.checked && data.entries.length === 0 ? (
        <Text size="sm">{t("backups.sealed.noOnlyEntries")}</Text>
      ) : null}
      <Text size="xs" c={toneColor("warning")}>
        {t(data.checked ? "backups.sealed.partlyChecked" : "backups.sealed.notChecked")}
      </Text>
    </Stack>
  );
}

/** 移走选中的封存备份: 先逐份列出独有内容 (和没选中的比), 再确认一次. */
function RemoveSealedButton({
  items,
  label,
  onRemoved,
}: {
  items: BackupSealedItem[];
  label: string;
  onRemoved?: () => void;
}) {
  const { t } = useTranslation("dataUsage");
  const refresh = useBackupRefresh();
  const [opened, setOpened] = useState(false);
  // 打开时定下是哪几份: 对话框开着时列表刷新不换内容
  const [chosen, setChosen] = useState<BackupSealedItem[]>([]);
  const preview = useMutation({ ...previewDatabaseBackupSealedMutation(), onError: refresh });
  const remove = useMutation({
    ...removeDatabaseBackupSealedMutation(),
    onSuccess: () => {
      setOpened(false);
      onRemoved?.();
      refresh();
    },
    onError: (error) => {
      refresh();
      // 独有内容变了: 按现在的重新列, 看过再点
      if (extractErrorMessage(error, "") === "changed") preview.mutate({ body: bodyOf(chosen) });
    },
  });
  const bodyOf = (list: BackupSealedItem[]) => ({
    items: list.map((item) => ({ name: item.name, size_bytes: item.size_bytes })),
  });
  const removalOf = (list: BackupSealedItem[]) => ({
    items: bodyOf(list).items.map((item) => ({
      ...item,
      basis: preview.data?.find((one) => one.name === item.name)?.basis ?? "",
    })),
  });
  return (
    <>
      <Button
        size="compact-xs"
        variant="light"
        disabled={items.length === 0}
        style={{ flexShrink: 0 }}
        onClick={() => {
          remove.reset();
          setChosen(items);
          setOpened(true);
          preview.mutate({ body: bodyOf(items) });
        }}
      >
        {label}
      </Button>
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("backups.sealed.removeTitle", { value: chosen.length })}
        size="simple"
        stickyFooter={false}
        submitting={remove.isPending}
        submitDisabled={!preview.data}
        submitColor={toneColor("danger")}
        submitLabel={t("backups.sealed.remove")}
        cancelLabel={t("confirm.cancel")}
        onSubmit={() => remove.mutate({ body: removalOf(chosen) })}
        error={
          remove.error ? refusal(t, remove.error, t("backups.sealed.removeFailed")) : undefined
        }
      >
        <Stack gap="xs">
          {preview.isPending ? <Loader size="sm" /> : null}
          {preview.error ? (
            <QueryError
              error={refusal(t, preview.error, t("backups.sealed.removeFailed"))}
              onRetry={() => preview.mutate({ body: bodyOf(chosen) })}
            />
          ) : null}
          {chosen.map((item) => {
            const unique = preview.data?.find((one) => one.name === item.name);
            return (
              <Stack key={item.name} gap={4}>
                <Text size="xs" ff="monospace" style={WRAP}>
                  {item.name}
                </Text>
                {unique ? <UniqueContents data={unique} /> : null}
              </Stack>
            );
          })}
          <Text size="xs" c="dimmed">
            {t("backups.sealed.removeNote")}
          </Text>
        </Stack>
      </FormModal>
    </>
  );
}

/** 封存的备份: 为什么封存、占多大; 只有用户能移走. */
function SealedList({ items }: { items: BackupSealedItem[] }) {
  const { t } = useTranslation("dataUsage");
  const [picked, setPicked] = useState<string[]>([]);
  if (items.length === 0) return null;
  const size = items.reduce((total, item) => total + item.size_bytes, 0);
  const selected = items.filter((item) => picked.includes(item.name));
  return (
    <Stack gap={4} data-testid="backup-sealed">
      <Text size="sm" fw={600}>
        {t("backups.sealed.title", { value: items.length, size: formatFileSize(size) })}
      </Text>
      <Text size="xs" c="dimmed">
        {t("backups.sealed.note")}
      </Text>
      {items.length > 1 ? (
        <Group gap="xs">
          <Checkbox
            size="xs"
            label={t("backups.sealed.selectAll")}
            checked={selected.length === items.length}
            indeterminate={selected.length > 0 && selected.length < items.length}
            onChange={(event) =>
              setPicked(event.currentTarget.checked ? items.map((item) => item.name) : [])
            }
          />
          <RemoveSealedButton
            items={selected}
            label={t("backups.sealed.removeSelected", { value: selected.length })}
            onRemoved={() => setPicked([])}
          />
        </Group>
      ) : null}
      {items.map((item) => (
        <Group key={item.name} gap="xs" wrap="nowrap">
          {items.length > 1 ? (
            <Checkbox
              size="xs"
              aria-label={item.name}
              checked={picked.includes(item.name)}
              onChange={(event) => {
                const on = event.currentTarget.checked;
                setPicked((now) =>
                  on ? [...now, item.name] : now.filter((name) => name !== item.name),
                );
              }}
            />
          ) : null}
          <RemoveSealedButton items={[item]} label={t("backups.sealed.remove")} />
          <Text size="xs" c="dimmed" style={WRAP}>
            {t("backups.sealed.item", {
              name: item.name,
              size: formatFileSize(item.size_bytes),
              time: formatTime(item.sealed_at),
              cause: item.cause.join(", "),
            })}
          </Text>
        </Group>
      ))}
    </Stack>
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
  const { data, error, refetch } = useQuery(listDatabaseBackupsOptions());

  // (fork) 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = error != null && (
    <QueryError error={error} title={t("backups.loadError")} onRetry={() => void refetch()} />
  );
  if (!data) return failure || <Loader size="sm" />;

  return (
    <Stack gap="xs" data-testid="backup-details">
      {failure}
      <Text size="xs" c="dimmed">
        {t(data.cleanup_enabled ? "backups.lossOnly" : "backups.paused")}
      </Text>
      {data.auto_enabled ? null : (
        <Text size="xs" c={toneColor("warning")}>
          {t("backups.disabled")}
        </Text>
      )}
      <WarningLines warnings={data.warnings} />
      <DismissLines warnings={data.warnings} />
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
                {data.cleanup_enabled ? <Table.Th>{t("backups.columns.why")}</Table.Th> : null}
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
                  {data.cleanup_enabled ? (
                    <Table.Td>
                      <Text size="xs" c={entry.keep ? undefined : "dimmed"}>
                        {entry.drop_reason
                          ? t(`backups.drop.${entry.drop_reason}`)
                          : entry.reasons
                              .map((reason) => t(`backups.reasons.${reason}`))
                              .join(" / ")}
                      </Text>
                    </Table.Td>
                  ) : null}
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
      {data.cleanup_enabled ? (
        <>
          <SealedList items={data.sealed} />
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
        </>
      ) : null}
    </Stack>
  );
}
