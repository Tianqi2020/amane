import {
  Alert,
  Anchor,
  Badge,
  Button,
  Checkbox,
  Collapse,
  Group,
  Loader,
  Paper,
  Stack,
  Table,
  Text,
  UnstyledButton,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ProvenanceStage, StaleProvenanceSortField } from "@/client/types.gen";
import {
  PROVENANCE_PAGE_SIZE,
  useProvenanceSummary,
  useRedoProvenanceStage,
  useStaleProvenance,
} from "@/hooks/use-provenance";
import { QueryError } from "@/components/common/query-error";
import { extractErrorMessage } from "@/lib/api-error";
import { ListPagination } from "@/components/common/list-pagination";
import { SortableTh } from "@/components/common/sortable-th";
import { useLocalSort } from "@/lib/table-sort";
import { confirm } from "@/lib/confirm";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const SHOWN_KEYS = 3;
// (fork) 排序字段即接口的 StaleProvenanceSortField; 服务端分页, 排序交给接口 (改动项由接口算出, 不排).
type SortField = StaleProvenanceSortField;
const SORT_FIELDS: readonly SortField[] = ["number", "recorded_at"];

export function useStageLabels(): Record<ProvenanceStage, string> {
  const { t } = useTranslation("settings");
  return useMemo(
    () => ({
      aggregate: t("provenance.stages.aggregate"),
      translate: t("provenance.stages.translate"),
      images: t("provenance.stages.images"),
      legacy_nfo: t("provenance.stages.legacy_nfo"),
      nfo_write: t("provenance.stages.nfo_write"),
    }),
    [t],
  );
}

export interface AffectedFocus {
  stage: ProvenanceStage | null;
  /** 每次请求递增, 同一步骤再次请求也会重新展开. */
  nonce: number;
}

interface AffectedFilmsCardProps {
  /** 保存设置后的提示链接到这里: 展开并选中该步骤 (stage 为空只展开). */
  focus?: AffectedFocus | null;
}

/** 没有受影响的片时不渲染; 有则默认折叠, 展开后按步骤列出并可只重做该步骤. */
export function AffectedFilmsCard({ focus }: AffectedFilmsCardProps) {
  const { t, i18n } = useTranslation("settings");
  const summaryQuery = useProvenanceSummary();
  const { data: summary, error } = summaryQuery;
  const [opened, setOpened] = useState(false);
  const [stage, setStage] = useState<ProvenanceStage | null>(null);
  const [page, setPage] = useState(1);
  const { sortBy, order, onSort: toggleSort } = useLocalSort("affected.films", SORT_FIELDS);
  const onSort = (field: SortField) => {
    toggleSort(field);
    setPage(1);
  };
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [allStale, setAllStale] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  // 外部请求 (保存设置后的提示) 展开并选中某步骤: 在渲染中随属性变化调整状态.
  const [appliedFocus, setAppliedFocus] = useState<AffectedFocus | null>(null);
  if (focus && focus !== appliedFocus) {
    setAppliedFocus(focus);
    setOpened(true);
    setStage(focus.stage);
    setPage(1);
    setSelected(new Set());
    setAllStale(false);
  }
  useEffect(() => {
    if (appliedFocus) rootRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [appliedFocus]);

  const stale = useStaleProvenance(opened ? stage : null, page, sortBy, order);
  const redo = useRedoProvenanceStage((result) => {
    const parts = [t("provenance.result.dispatched", { count: result.dispatched })];
    if (result.already_queued > 0) {
      parts.push(t("provenance.result.alreadyQueued", { count: result.already_queued }));
    }
    if (result.no_file > 0) parts.push(t("provenance.result.noFile", { count: result.no_file }));
    if (result.missing > 0) parts.push(t("provenance.result.missing", { count: result.missing }));
    notifications.show({
      color: notificationColor("success"),
      message: parts.join(t("provenance.result.separator")),
    });
    setSelected(new Set());
    setAllStale(false);
  });

  const stageLabels = useStageLabels();

  // (fork) 读取失败要说出来, 不能整张卡片消失.
  if (error) {
    return <QueryError error={summaryQuery.error} onRetry={() => void summaryQuery.refetch()} />;
  }
  if (!summary) return null;
  const affectedTotal = summary.stages.reduce((sum, item) => sum + item.stale_settings, 0);
  const codeTotal = summary.stages.reduce((sum, item) => sum + item.stale_code, 0);
  if (affectedTotal === 0 && codeTotal === 0) return null;

  const current = summary.stages.find((item) => item.stage === stage) ?? null;
  const items = stale.data?.items ?? [];
  const staleCount = current?.stale_settings ?? 0;
  const pageIds = items.map((item) => item.metadata_id);
  const pageAllSelected = pageIds.length > 0 && pageIds.every((id) => allStale || selected.has(id));
  const selectedCount = allStale ? staleCount : selected.size;
  const pageCount = Math.max(1, Math.ceil((stale.data?.total ?? 0) / PROVENANCE_PAGE_SIZE));

  const openStage = (next: ProvenanceStage) => {
    setStage(next === stage ? null : next);
    setPage(1);
    setSelected(new Set());
    setAllStale(false);
  };
  const togglePage = (checked: boolean) => {
    setAllStale(false);
    setSelected((prev) => {
      const next = new Set(prev);
      for (const id of pageIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  };
  const toggleOne = (id: number, checked: boolean) => {
    setAllStale(false);
    setSelected((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  };
  const submit = () => {
    if (!stage) return;
    const body = allStale
      ? { stage, all_stale: true, seen: stale.data?.seen }
      : { stage, metadata_ids: [...selected].toSorted((a, b) => a - b) };
    if (stage !== "nfo_write") return redo.mutate({ body });
    // 这一步按整理任务做, 会挪文件: 先问.
    const title = t("provenance.redo", { count: selectedCount });
    void confirm({
      title,
      message: t("provenance.redoHint.nfo_write"),
      confirmLabel: title,
    }).then((ok) => {
      if (ok) redo.mutate({ body });
    });
  };

  return (
    <Paper withBorder p="md" ref={rootRef} data-testid="affected-films">
      <UnstyledButton onClick={() => setOpened((value) => !value)} w="100%">
        <Group gap="xs" wrap="nowrap">
          {opened ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
          <Text fw={600}>{t("provenance.title")}</Text>
          {affectedTotal > 0 && (
            <Badge color={toneColor("warning")} variant="light">
              {t("provenance.badge", {
                count: summary.stages.filter((item) => item.stale_settings > 0).length,
              })}
            </Badge>
          )}
        </Group>
      </UnstyledButton>
      <Collapse expanded={opened}>
        <Stack gap="sm" mt="sm">
          <Text size="sm" c="dimmed">
            {t("provenance.intro", { version: summary.code_version })}
          </Text>
          <Table withRowBorders={false} verticalSpacing={4}>
            <Table.Tbody>
              {summary.stages.map((item) => {
                const active = item.stage === stage;
                return (
                  <Table.Tr key={item.stage}>
                    <Table.Td w="25%">
                      <Text size="sm" fw={active ? 600 : 400}>
                        {stageLabels[item.stage]}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c={item.stale_settings > 0 ? undefined : "dimmed"}>
                        {t("provenance.settingsChanged", {
                          count: item.stale_settings,
                        })}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm" c={item.stale_code > 0 ? undefined : "dimmed"}>
                        {t("provenance.codeChanged", {
                          count: item.stale_code,
                        })}
                      </Text>
                    </Table.Td>
                    <Table.Td ta="right">
                      {item.stale_settings > 0 && (
                        <Anchor
                          component="button"
                          type="button"
                          size="sm"
                          onClick={() => openStage(item.stage)}
                        >
                          {active ? t("provenance.hide") : t("provenance.show")}
                        </Anchor>
                      )}
                    </Table.Td>
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>

          {stage && (
            <Stack gap="xs" data-testid="affected-films-list">
              <Text size="sm" c="dimmed">
                {t(`provenance.redoHint.${stage}`)}
              </Text>
              {stale.isLoading && <Loader size="sm" />}
              {stale.error && (
                <Alert color={toneColor("danger")} variant="light">
                  {extractErrorMessage(stale.error, t("provenance.loadError"))}
                </Alert>
              )}
              {items.length > 0 && (
                <Table highlightOnHover verticalSpacing={4}>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th w={36}>
                        <Checkbox
                          size="xs"
                          aria-label={t("provenance.selectPage")}
                          checked={pageAllSelected}
                          indeterminate={!pageAllSelected && pageIds.some((id) => selected.has(id))}
                          onChange={(event) => togglePage(event.currentTarget.checked)}
                        />
                      </Table.Th>
                      <SortableTh
                        field="number"
                        label={t("provenance.col.number")}
                        sortBy={sortBy}
                        order={order}
                        onSort={onSort}
                      />
                      <SortableTh
                        field="recorded_at"
                        label={t("provenance.col.recordedAt")}
                        sortBy={sortBy}
                        order={order}
                        onSort={onSort}
                      />
                      <Table.Th>{t("provenance.col.changedKeys")}</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {items.map((item) => (
                      <Table.Tr key={item.metadata_id}>
                        <Table.Td>
                          <Checkbox
                            size="xs"
                            aria-label={item.number}
                            checked={allStale || selected.has(item.metadata_id)}
                            onChange={(event) =>
                              toggleOne(item.metadata_id, event.currentTarget.checked)
                            }
                          />
                        </Table.Td>
                        <Table.Td>
                          <Text size="sm" ff="monospace">
                            {item.number}
                          </Text>
                        </Table.Td>
                        <Table.Td>
                          <Text size="sm">
                            {item.recorded_at
                              ? new Date(item.recorded_at).toLocaleString(i18n.language)
                              : "-"}
                          </Text>
                        </Table.Td>
                        <Table.Td>
                          <Text size="xs" ff="monospace" c="dimmed">
                            {item.changed_keys.slice(0, SHOWN_KEYS).join(", ")}
                            {item.changed_keys.length > SHOWN_KEYS
                              ? t("provenance.moreKeys", {
                                  count: item.changed_keys.length - SHOWN_KEYS,
                                })
                              : ""}
                          </Text>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              )}
              <ListPagination totalPages={pageCount} page={page} onChange={setPage} />
              {pageAllSelected && staleCount > pageIds.length && (
                <Text size="sm">
                  {allStale
                    ? t("provenance.allSelected", { count: staleCount })
                    : t("provenance.pageSelected", {
                        count: pageIds.length,
                      })}{" "}
                  <Anchor
                    component="button"
                    type="button"
                    size="sm"
                    onClick={() => setAllStale(!allStale)}
                  >
                    {allStale
                      ? t("provenance.clearSelection")
                      : t("provenance.selectAll", { count: staleCount })}
                  </Anchor>
                </Text>
              )}
              <Group>
                <Button
                  size="xs"
                  disabled={selectedCount === 0}
                  loading={redo.isPending}
                  onClick={submit}
                >
                  {t("provenance.redo", { count: selectedCount })}
                </Button>
              </Group>
            </Stack>
          )}
        </Stack>
      </Collapse>
    </Paper>
  );
}
