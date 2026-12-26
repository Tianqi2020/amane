// (fork) 修改记录: 删除与改动之前留下的内容, 在这里查、看改了什么、恢复.
import { Alert, Badge, Button, Group, Paper, Stack, Table, Text, TextInput } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getUndoRecordOptions,
  listUndoRecordsOptions,
  restoreUndoBatchMutation,
  restoreUndoRecordMutation,
  revertConfigChangeMutation,
} from "@/client/@tanstack/react-query.gen";
import type { UndoRecordItem, UndoRestoreResponse } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { FieldChanges } from "@/components/provenance/field-changes";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { useRecordNames } from "./record-names";

const PAGE_SIZE = 50;
const STATES = ["all", "open", "restored"] as const;
type State = (typeof STATES)[number];

/** 只看某一部影片 / 某一位演员的记录. */
export type UndoScope = { entity: "metadata" | "actors"; entityId: number };

function Outcome({ result }: { result: UndoRestoreResponse }) {
  const { t } = useTranslation("undo");
  const names = useRecordNames();
  const incomplete = result.missing.length > 0 || result.skipped.length > 0;
  return (
    <Alert color={toneColor(incomplete ? "warning" : "progress")} variant="light">
      <Stack gap={2}>
        <Text size="sm">
          {result.already ? t("result.already") : t("result.restored", { value: result.restored })}
        </Text>
        {result.missing.length > 0 ? (
          <Text size="xs">{t("result.missing", { value: result.missing.length })}</Text>
        ) : null}
        {result.missing.map((m) => (
          <Text size="xs" key={`m-${m.table}-${m.id}-${m.reason}`}>
            {names.table(m.table)} #{m.id}: {names.reason(m.reason)}
          </Text>
        ))}
        {result.skipped.length > 0 ? (
          <Text size="xs">{t("result.skipped", { value: result.skipped.length })}</Text>
        ) : null}
        {result.skipped.map((s) => (
          <Text size="xs" key={`s-${s.table}-${s.id}-${s.column}`}>
            {names.table(s.table)} #{s.id} {names.column(s.column)}: {names.reason(s.reason)}
          </Text>
        ))}
        {result.notes.map((note) => (
          <Text size="xs" key={note}>
            {note}
          </Text>
        ))}
      </Stack>
    </Alert>
  );
}

function Changes({ recordId }: { recordId: number }) {
  const { t } = useTranslation("undo");
  const names = useRecordNames();
  const detail = useQuery(getUndoRecordOptions({ path: { record_id: recordId } }));
  if (detail.data == null) {
    return detail.error == null ? null : (
      <Text size="xs" c={toneColor("danger")}>
        {extractErrorMessage(detail.error, t("failed"))}
      </Text>
    );
  }
  return (
    <Stack gap={4}>
      {detail.data.archive_missing ? <Text size="xs">{t("archiveMissing")}</Text> : null}
      {detail.data.changes.map((row) => (
        <Stack gap={0} key={`${row.table}-${row.id}-${row.op}-${row.label}`}>
          <Text size="xs" fw={600}>
            {t(`ops.${row.op}`)} {names.table(row.table)} {row.label}
          </Text>
          {row.op === "update"
            ? row.columns.map((column) => (
                <Text size="xs" key={column.column} style={{ wordBreak: "break-all" }}>
                  {names.column(column.column)}:{" "}
                  {column.secret
                    ? t("secretChanged")
                    : `${names.value(column.column, column.before)} → ${names.value(column.column, column.after)}`}
                </Text>
              ))
            : null}
        </Stack>
      ))}
      {detail.data.truncated ? <Text size="xs">{t("truncated")}</Text> : null}
    </Stack>
  );
}

export function UndoRecordsPanel({ scope }: { scope?: UndoScope }) {
  const { t, i18n } = useTranslation("undo");
  const queryClient = useQueryClient();
  const names = useRecordNames();
  const [state, setState] = useState<State>("all");
  const [search, setSearch] = useState("");
  const [query] = useDebouncedValue(search.trim(), 300);
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState<number | null>(null);
  const [result, setResult] = useState<UndoRestoreResponse | null>(null);

  const list = useQuery({
    ...listUndoRecordsOptions({
      query: {
        q: query || undefined,
        entity: scope?.entity,
        entity_id: scope?.entityId,
        restored: state === "all" ? undefined : state === "restored",
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  // 放回的可能是任何东西, 整个缓存作废.
  const done = (data: UndoRestoreResponse) => {
    setResult(data);
    void queryClient.invalidateQueries();
  };
  const restore = useMutation({ ...restoreUndoRecordMutation(), onSuccess: done });
  const restoreBatch = useMutation({ ...restoreUndoBatchMutation(), onSuccess: done });
  // 设置的改回走保存设置那条路, 不走通用恢复.
  const revertConfig = useMutation({
    ...revertConfigChangeMutation(),
    onSuccess: (data) => {
      notifications.show({
        message: [
          t("config.reverted", { value: data.reverted }),
          ...data.skipped.map(names.settingLine),
        ].join("\n"),
        color: data.skipped.length > 0 ? "yellow" : "teal",
        style: { whiteSpace: "pre-line" },
      });
      void queryClient.invalidateQueries();
    },
  });

  async function onRestore(item: UndoRecordItem, whole: boolean) {
    const ok = await confirm({
      title: t("confirm.title"),
      message: t(
        item.kind === "config_change" ? "config.confirm" : whole ? "confirm.batch" : "confirm.one",
        { title: names.title(item) },
      ),
      confirmLabel: t("restore"),
      danger: false,
    });
    if (!ok) return;
    setResult(null);
    if (item.kind === "config_change") revertConfig.mutate({ path: { record_id: item.id } });
    else if (whole && item.batch) restoreBatch.mutate({ path: { batch: item.batch } });
    else restore.mutate({ path: { record_id: item.id } });
  }

  const total = list.data?.total ?? 0;
  const error = list.error ?? restore.error ?? restoreBatch.error ?? revertConfig.error;
  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Group gap="sm" wrap="wrap">
            <Text size="sm" c="dimmed">
              {t("summary", {
                total,
                size: ((list.data?.total_bytes ?? 0) / 1024 / 1024).toFixed(1),
              })}
            </Text>
            <EnumToggle
              options={STATES}
              value={state}
              getLabel={(v) => t(`states.${v}`)}
              onChange={(next) => {
                setState(next);
                setPage(1);
              }}
            />
            <TextInput
              aria-label={t("search")}
              placeholder={t("search")}
              value={search}
              onChange={(e) => {
                setSearch(e.currentTarget.value);
                setPage(1);
              }}
            />
          </Group>
        }
      />
      {error != null ? (
        <Alert color={toneColor("danger")} variant="light">
          {extractErrorMessage(error, t("failed"))}
        </Alert>
      ) : null}
      {result != null ? <Outcome result={result} /> : null}
      {list.data?.items.length === 0 ? <EmptyState message={t("empty")} /> : null}
      {(list.data?.items.length ?? 0) > 0 ? (
        <Paper withBorder radius="md" p="md">
          <Table fz="sm">
            <Table.Tbody>
              {list.data?.items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <Stack gap={4}>
                      <Text size="sm">{names.title(item)}</Text>
                      <Text size="xs" c="dimmed">
                        {new Date(item.created_at).toLocaleString(i18n.language)}
                        {item.origin === "user" ? "" : ` · ${t("bySystem")}`}
                      </Text>
                      {item.blocked_reason ? (
                        <Text size="xs" c={toneColor("danger")}>
                          {item.blocked_reason}
                        </Text>
                      ) : null}
                      {open === item.id ? <Changes recordId={item.id} /> : null}
                    </Stack>
                  </Table.Td>
                  <Table.Td w={1}>
                    <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
                      <Button
                        size="compact-xs"
                        variant="subtle"
                        style={{ flexShrink: 0 }}
                        onClick={() => setOpen(open === item.id ? null : item.id)}
                      >
                        {t("detail")}
                      </Button>
                      {!item.restored_at && item.restored_note ? (
                        <Badge variant="light" color="gray" style={{ flexShrink: 0 }}>
                          {t("states.partial")}
                        </Badge>
                      ) : null}
                      {item.restored_at ? (
                        <Badge variant="light" color="gray" style={{ flexShrink: 0 }}>
                          {t("states.restored")}
                        </Badge>
                      ) : (
                        <Button
                          size="compact-xs"
                          variant="light"
                          disabled={item.blocked_reason != null}
                          loading={
                            restore.isPending && restore.variables?.path.record_id === item.id
                          }
                          onClick={() => void onRestore(item, false)}
                        >
                          {t("restore")}
                        </Button>
                      )}
                      {item.batch && !item.restored_at ? (
                        <Button
                          size="compact-xs"
                          variant="default"
                          loading={restoreBatch.isPending}
                          onClick={() => void onRestore(item, true)}
                        >
                          {t("restoreBatch")}
                        </Button>
                      ) : null}
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Paper>
      ) : null}
      <ListPagination totalPages={Math.ceil(total / PAGE_SIZE)} page={page} onChange={setPage} />
    </Stack>
  );
}

/** 影片页、演员页上的「这一条的修改记录」入口. */
export function UndoRecordsButton({ scope }: { scope: UndoScope }) {
  const { t } = useTranslation("undo");
  const [opened, setOpened] = useState(false);
  return (
    <>
      <Button size="sm" variant="default" onClick={() => setOpened(true)}>
        {t("title")}
      </Button>
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("title")}
        cancelLabel={t("close")}
      >
        {opened ? <UndoRecordsPanel scope={scope} /> : null}
        {opened && scope.entity === "metadata" && scope.entityId !== undefined ? (
          <FieldChanges metadataId={scope.entityId} />
        ) : null}
      </FormModal>
    </>
  );
}
