// (fork) 修改记录: 删除与改动之前留下的内容, 在这里查、看改了什么、恢复.
import {
  Alert,
  Badge,
  Button,
  Center,
  Flex,
  Group,
  Loader,
  Paper,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import { IconHistory } from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getUndoRecordOptions,
  listUndoRecordsOptions,
  restoreUndoBatchMutation,
  restoreUndoRecordMutation,
  revertConfigChangeMutation,
} from "@/client/@tanstack/react-query.gen";
import type { UndoRecordItem, UndoRestoreResponse } from "@/client/types.gen";
import { operatorLabel } from "@/lib/operator-label";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { QueryError } from "@/components/common/query-error";
import { SettingsLink } from "@/components/common/settings-link";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { FieldChanges } from "@/components/provenance/field-changes";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { useRawSearchValue, useSearchUpdater, useUrlEnum, useUrlPage } from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { useRecordNames } from "./record-names";

const PAGE_SIZE = 50;
export const UNDO_STATES = ["all", "open", "restored"] as const;
type State = (typeof UNDO_STATES)[number];

/** 只看某一部影片 / 某一位演员的记录. */
export type UndoScope = { entity: "metadata" | "actors"; entityId: number };

function Outcome({ result }: { result: UndoRestoreResponse }) {
  const { t } = useTranslation("undo");
  const names = useRecordNames();
  const incomplete = result.missing.length > 0 || result.skipped.length > 0;
  return (
    <Alert color={toneColor(incomplete ? "warning" : "success")} variant="light">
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

/** 搜索词、状态、页码: 整页写进地址; 弹窗里 (看某一条的) 只记在本地. */
function useFilters(local: boolean) {
  const [urlState, setUrlState] = useUrlEnum("state", UNDO_STATES, "all");
  const [urlPage, setUrlPage] = useUrlPage();
  const urlSearch = useRawSearchValue("q");
  const update = useSearchUpdater();
  const [localState, setLocalState] = useState<State>("all");
  const [localPage, setLocalPage] = useState(1);
  const [search, setText] = useState(!local && typeof urlSearch === "string" ? urlSearch : "");

  const setSearch = (value: string) => {
    setText(value);
    if (local) setLocalPage(1);
    else update({ q: value || undefined, page: undefined });
  };
  const setState = (value: State) => {
    if (!local) return setUrlState(value);
    setLocalState(value);
    setLocalPage(1);
  };
  const clear = () => {
    setText("");
    if (local) {
      setLocalState("all");
      setLocalPage(1);
    } else update({ q: undefined, state: undefined, page: undefined });
  };
  return {
    search,
    setSearch,
    state: local ? localState : urlState,
    setState,
    page: local ? localPage : urlPage,
    setPage: local ? setLocalPage : setUrlPage,
    clear,
  };
}

export function UndoRecordsPanel({ scope, end }: { scope?: UndoScope; end?: ReactNode }) {
  const { t } = useTranslation("undo");
  const queryClient = useQueryClient();
  const names = useRecordNames();
  const { search, setSearch, state, setState, page, setPage, clear } = useFilters(scope != null);
  const [query] = useDebouncedValue(search.trim(), 300);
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
        color: data.skipped.length > 0 ? toneColor("warning") : toneColor("success"),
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
  const error = restore.error ?? restoreBatch.error ?? revertConfig.error;
  const filtered = query !== "" || state !== "all";
  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Group gap="sm" wrap="wrap">
            {list.data != null ? (
              <Text size="sm" c="dimmed">
                {t("summary", { total, size: formatFileSize(list.data.total_bytes) })}
              </Text>
            ) : null}
            <EnumToggle
              options={UNDO_STATES}
              value={state}
              getLabel={(v) => t(`states.${v}`)}
              onChange={setState}
            />
            <TextInput
              aria-label={t("search")}
              placeholder={t("search")}
              value={search}
              onChange={(e) => setSearch(e.currentTarget.value)}
            />
            <SettingsLink variant="text" section="cleanup" block="undo" label={t("settings")} />
          </Group>
        }
        end={end}
      />
      {error != null ? (
        <Alert color={toneColor("danger")} variant="light">
          {extractErrorMessage(error, t("failed"))}
        </Alert>
      ) : null}
      {list.error != null ? (
        <QueryError error={list.error} onRetry={() => void list.refetch()} />
      ) : null}
      {result != null ? <Outcome result={result} /> : null}
      {list.isPending ? (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      ) : null}
      {list.data?.items.length === 0 ? (
        filtered ? (
          <EmptyState variant="filtered" onClearFilters={clear} />
        ) : (
          <EmptyState message={t("empty")} />
        )
      ) : null}
      {(list.data?.items.length ?? 0) > 0 ? (
        <Paper withBorder radius="md" p="md">
          <Table fz="sm">
            <Table.Tbody>
              {list.data?.items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <Stack gap={4}>
                      {/* 窄屏按钮排到标题下面一行, 「改了什么」另占整行. */}
                      <Flex
                        direction={{ base: "column", md: "row" }}
                        justify="space-between"
                        align="flex-start"
                        gap="xs"
                      >
                        <Stack gap={4} style={{ minWidth: 0, wordBreak: "break-word" }}>
                          <Text size="sm">{names.title(item)}</Text>
                          <Text size="xs" c="dimmed">
                            {new Date(item.created_at).toLocaleString()}
                            {` · ${operatorLabel(t, item.origin)}`}
                          </Text>
                          {item.blocked_reason ? (
                            <Text size="xs" c={toneColor("danger")}>
                              {item.blocked_reason}
                            </Text>
                          ) : null}
                        </Stack>
                        <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
                          {/* 设置改动的内容已写在标题里, 没有可展开的明细. */}
                          {item.kind !== "config_change" && (
                            <Button
                              size="compact-xs"
                              variant="subtle"
                              style={{ flexShrink: 0 }}
                              aria-expanded={open === item.id}
                              onClick={() => setOpen(open === item.id ? null : item.id)}
                            >
                              {open === item.id ? t("detailHide") : t("detail")}
                            </Button>
                          )}
                          {!item.restored_at && item.restored_note ? (
                            <Badge
                              size="sm"
                              variant="light"
                              color={toneColor("neutral")}
                              style={{ flexShrink: 0 }}
                            >
                              {t("states.partial")}
                            </Badge>
                          ) : null}
                          {item.restored_at ? (
                            <Badge
                              size="sm"
                              variant="light"
                              color={toneColor("neutral")}
                              style={{ flexShrink: 0 }}
                            >
                              {t("states.restored")}
                            </Badge>
                          ) : (
                            <Button
                              size="compact-xs"
                              variant="light"
                              style={{ flexShrink: 0 }}
                              disabled={item.blocked_reason != null}
                              loading={
                                (restore.isPending &&
                                  restore.variables?.path.record_id === item.id) ||
                                (revertConfig.isPending &&
                                  revertConfig.variables?.path.record_id === item.id)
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
                              style={{ flexShrink: 0 }}
                              loading={
                                restoreBatch.isPending &&
                                restoreBatch.variables?.path.batch === item.batch
                              }
                              onClick={() => void onRestore(item, true)}
                            >
                              {t("restoreBatch")}
                            </Button>
                          ) : null}
                        </Group>
                      </Flex>
                      {open === item.id ? <Changes recordId={item.id} /> : null}
                    </Stack>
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

/** 某一部影片 / 某一位演员的修改记录弹窗; 影片页从「更多」菜单打开. */
export function UndoRecordsModal({
  scope,
  opened,
  onClose,
}: {
  scope: UndoScope;
  opened: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation("undo");
  return (
    <FormModal opened={opened} onClose={onClose} title={t("title")} cancelLabel={t("close")}>
      {opened ? <UndoRecordsPanel scope={scope} /> : null}
      {opened && scope.entity === "metadata" ? <FieldChanges metadataId={scope.entityId} /> : null}
    </FormModal>
  );
}

/** 演员页上的「这一条的修改记录」入口. */
export function UndoRecordsButton({ scope }: { scope: UndoScope }) {
  const { t } = useTranslation("undo");
  const [opened, setOpened] = useState(false);
  return (
    <>
      <Button
        size="sm"
        variant="default"
        leftSection={<IconHistory size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("title")}
      </Button>
      <UndoRecordsModal scope={scope} opened={opened} onClose={() => setOpened(false)} />
    </>
  );
}
