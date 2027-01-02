import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Group,
  NumberInput,
  Paper,
  Select,
  Stack,
  Table,
  Text,
  TagsInput,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { QueryError } from "@/components/common/query-error";
import { useLocalEnumPref, useLocalPref } from "@/lib/ui-prefs";
import { useTranslation } from "react-i18next";
import {
  recomputeAdoptMutation,
  recomputeGetResultOptions,
  recomputeListResultsOptions,
  recomputeListRunsOptions,
  recomputeListRunsQueryKey,
  recomputeStartMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  CastPreviewItem,
  RecomputeResultItem,
  RecomputeResultSortField,
  RecomputeRunItem,
} from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { ChangeBadge } from "@/components/lineage/cast-changes-table";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { SelectionBar } from "@/components/common/selection-bar";
import { SortableTh } from "@/components/common/sortable-th";
import { useIdSelection } from "@/hooks/use-id-selection";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const SCOPES = ["all", "rule_change_id", "stale_since", "metadata_ids"] as const;
type Scope = (typeof SCOPES)[number];
/** 按字段组缩小范围 (与 `RecomputePayload.fields` 一致): 只重算这些字段有值的片 (翻译 = 上次因没开模型而没法翻译的片). */
const FIELD_GROUPS = ["actors", "tags", "studio", "dates", "translation", "rating"] as const;
type FieldGroup = (typeof FIELD_GROUPS)[number];
const STATUSES = ["differs", "needs_model", "failed", "no_online_source", "same"] as const;
const PAGE_SIZE = 50;
/** 每秒几部的默认值, 与 `RecomputePayload.max_per_second` 一致. */
const DEFAULT_RATE = 30;

// (fork) 运行记录表一次取全 (最多 50 条), 前端排序; 状态徽标与计数合在「进度」列, 按完成比例排.
const RUN_COLUMNS = ["run", "scope", "progress", "updated"] as const;
type RunSortField = (typeof RUN_COLUMNS)[number];
// 逐片结果表服务端分页, 排序交给接口 (状态按 differs / needs_model / failed / no_online_source / same 的语义顺序, 不按字母).
type ResultSortField = RecomputeResultSortField;
const RESULT_COLUMNS: readonly ResultSortField[] = ["number", "status", "changed_fields"];

function statusColor(status: string): string {
  if (status === "differs") return toneColor("warning");
  if (status === "failed") return toneColor("danger");
  if (status === "same") return toneColor("success");
  return toneColor("neutral");
}

/** 字段名走 i18n (没有翻译的原样显示). */
function useFieldLabel() {
  const { t } = useTranslation("lineage");
  return (name: string) => t(`recompute.fields.${name}`, { defaultValue: name });
}

function show(value: unknown): string {
  if (value === null || value === undefined) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

interface UnmaskReviewSpan {
  masked: string;
  options: string[];
}

/** 差异明细里 ``unmask_review`` 的各处 (后端 ``SandboxOutcome.unmask_review``); 格式不对的项跳过. */
function unmaskReviewSpans(value: unknown): UnmaskReviewSpan[] {
  if (!Array.isArray(value)) return [];
  const out: UnmaskReviewSpan[] = [];
  for (const item of value) {
    if (typeof item !== "object" || item === null || !("masked" in item) || !("options" in item))
      continue;
    const { masked, options } = item;
    if (typeof masked !== "string" || !Array.isArray(options)) continue;
    out.push({ masked, options: options.filter((o): o is string => typeof o === "string") });
  }
  return out;
}

/** (fork) 采用后演员表会怎么变、为什么, 依据只写站名与反证区间. */
function CastPreview({ items }: { items: CastPreviewItem[] }) {
  const { t } = useTranslation("lineage");
  return items.map((item) => {
    const listings = item.basis?.listings ?? [];
    const pages = item.basis?.pages ?? [];
    const counter = item.basis?.counter ?? [];
    return (
      <Stack key={`${item.change}-${item.person}`} gap={0}>
        <Group gap={4}>
          <ChangeBadge change={item.change} />
          <Text size="xs">
            {item.person_before ? `${item.person_before} → ` : ""}
            {item.person}: {t(`cast.reason.${item.reason}`)}
          </Text>
        </Group>
        <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
          {[
            item.reason_text,
            listings.length > 0 &&
              `${t("cast.evidence.listings", { n: listings.length })}: ${listings
                .map((l) => `${l.site} ${l.written}`)
                .join(", ")}`,
            pages.length > 0 &&
              `${t("cast.evidence.pages", { n: pages.length })}: ${pages.map((p) => p.site).join(", ")}`,
            counter.length > 0 &&
              `${t("cast.evidence.counter", { n: counter.length })}: ${counter
                .map((c) => `${c.site} ${c.low ?? "?"} ~ ${c.high ?? "?"}`)
                .join(", ")}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Text>
      </Stack>
    );
  });
}

export function ResultDetail({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("lineage");
  const fieldLabel = useFieldLabel();
  const query = useQuery(recomputeGetResultOptions({ path: { metadata_id: metadataId } }));
  const { data } = query;
  // (fork) 明细读取失败要说出来.
  if (query.isError && !data) {
    return <QueryError error={query.error} onRetry={() => void query.refetch()} />;
  }
  if (!data) return null;
  const entries = Object.entries(data.detail ?? {});
  return (
    <Stack gap={4}>
      {data.error && (
        <Text size="xs" c={toneColor("danger")}>
          {data.error}
        </Text>
      )}
      {entries.map(([name, diff]) => (
        <Stack key={name} gap={0}>
          <Text size="xs" style={{ wordBreak: "break-all" }}>
            <b>{fieldLabel(name)}</b>: {show(diff.stored)} → {show(diff.candidate)}
            {(data.spelling_only ?? []).includes(name) ? ` (${t("recompute.spellingOnly")})` : ""}
          </Text>
          {unmaskReviewSpans(diff.unmask_review).map((span, i) => (
            <Text key={i} size="xs" c={toneColor("warning")}>
              {t("recompute.unmaskReview", {
                masked: span.masked,
                options: span.options.join(" / "),
              })}
            </Text>
          ))}
        </Stack>
      ))}
      <CastPreview items={data.cast_changes ?? []} />
      {(data.needs_model ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.needsModelSteps", {
            list: (data.needs_model ?? [])
              .map((step) =>
                t(`recompute.steps.${step.split(":")[0]}`, {
                  defaultValue: step,
                }),
              )
              .join(", "),
          })}
        </Text>
      )}
      {(data.locked_fields ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.lockedFields", {
            list: (data.locked_fields ?? []).map(fieldLabel).join(", "),
          })}
        </Text>
      )}
      {(data.changed_sites ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.changedSites", {
            list: (data.changed_sites ?? []).join(", "),
          })}
        </Text>
      )}
      {(data.raw_only_sites ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.rawOnlySites", {
            list: (data.raw_only_sites ?? []).join(", "),
          })}
        </Text>
      )}
    </Stack>
  );
}

function activeScopeKey(runId: string | null, status: string, field: string): string {
  return `${runId ?? ""}|${status}|${field.trim()}`;
}

function resumable(run: RecomputeRunItem): boolean {
  // 指定影片 id 的范围没有存 id 列表 (只存个数), 续跑不了; 其它范围用 run_id 接着做.
  return (run.state === "interrupted" || run.state === "failed") && run.scope !== "metadata_ids";
}

function RunSummary({ run }: { run: RecomputeRunItem }) {
  const { t } = useTranslation("lineage");
  const counts = run.counts ?? {};
  return (
    <Group gap="xs">
      <Badge size="sm" variant="light" color={toneColor("neutral")}>
        {t(`recompute.state.${run.state}`, { defaultValue: run.state })}
      </Badge>
      <Text size="xs" c="dimmed">
        {run.done ?? 0} / {run.total ?? 0}
      </Text>
      {STATUSES.map((s) =>
        (counts[s] ?? 0) > 0 ? (
          <Badge key={s} size="sm" variant="light" color={statusColor(s)}>
            {t(`recompute.status.${s}`)} {counts[s]}
          </Badge>
        ) : null,
      )}
    </Group>
  );
}

export function RecomputePanel() {
  const { t } = useTranslation("lineage");
  const queryClient = useQueryClient();
  // (fork) 状态 / 字段筛选刷新后还在 (本机偏好, 不进地址). 范围不记住: 需要参数的范围 (规则编号 / 时间 / 影片 id) 的参数不记,
  // 只记范围的话刷新后范围在、参数空, 对不上; 默认「全部」不需要参数, 刷新回到它.
  const [scope, setScope] = useState<Scope>("all");
  const [ruleId, setRuleId] = useState("");
  const [idsText, setIdsText] = useState("");
  const [allowModel, setAllowModel] = useState(false);
  const [fieldGroups, setFieldGroups] = useState<FieldGroup[]>([]);
  const [siteKeys, setSiteKeys] = useState<string[]>([]);
  const [reuseCache, setReuseCache] = useState(true);
  const [rate, setRate] = useState<number | string>(DEFAULT_RATE);
  const [runId, setRunId] = useState<string | null>(null);
  const [status, setStatus] = useLocalEnumPref("lineage.recompute.status", STATUSES, "differs");
  const [fieldFilter, setFieldFilter] = useLocalPref("lineage.recompute.field", "");
  const [page, setPage] = useState(1);
  const [staleSince, setStaleSince] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  // 选择只作用于可见集合: 换运行 / 状态 / 字段筛选即清空, 翻页也清空 (采用只对看得见的行).
  const { selected, selectedIds, toggleOne, clear } = useIdSelection(
    `${activeScopeKey(runId, status, fieldFilter)}`,
  );
  const runSort = useLocalSort("recompute.runs", RUN_COLUMNS);
  const resultSort = useLocalSort("recompute.results", RESULT_COLUMNS);
  const onResultSort = (field: ResultSortField) => {
    resultSort.onSort(field);
    setPage(1);
    clear();
  };

  const runs = useQuery({
    ...recomputeListRunsOptions(),
    refetchInterval: 5000,
  });
  const activeRun = runId ?? runs.data?.items[0]?.run_id ?? null;
  const results = useQuery({
    ...recomputeListResultsOptions({
      path: { run_id: activeRun ?? "" },
      query: {
        status,
        field: fieldFilter.trim() || undefined,
        page,
        page_size: PAGE_SIZE,
        sort: resultSort.sortBy,
        order: resultSort.order,
      },
    }),
    enabled: activeRun !== null,
  });

  const startRun = useMutation({
    ...recomputeStartMutation(),
    onSuccess: () => {
      notifications.show({
        color: notificationColor("success"),
        message: t("recompute.started"),
      });
      void queryClient.invalidateQueries({
        queryKey: recomputeListRunsQueryKey(),
      });
    },
    onError: (error) =>
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("recompute.startFailed")),
      }),
  });
  const adopt = useMutation({
    ...recomputeAdoptMutation(),
    onSuccess: (data) => {
      notifications.show({
        color: notificationColor("success"),
        message:
          t("recompute.adopted", {
            n: data.submitted,
            skipped: data.skipped?.length ?? 0,
          }) +
          ((data.stale?.length ?? 0) > 0
            ? ` ${t("recompute.adoptStale", { n: data.stale?.length ?? 0 })}`
            : ""),
      });
      clear();
    },
    onError: (error) =>
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("recompute.adoptFailed")),
      }),
  });

  const submit = () => {
    const ids = idsText
      .split(/[\s,]+/)
      .map((s) => Number.parseInt(s, 10))
      .filter((n) => Number.isFinite(n));
    startRun.mutate({
      body: {
        scope,
        rule_change_id: scope === "rule_change_id" ? ruleId.trim() || null : null,
        stale_since:
          scope === "stale_since" && staleSince ? new Date(staleSince).toISOString() : null,
        metadata_ids: scope === "metadata_ids" ? ids : [],
        fields: fieldGroups,
        sites: siteKeys.map((s) => s.trim()).filter((s) => s !== ""),
        reuse_cache: reuseCache,
        allow_model_calls: allowModel,
        max_per_second: typeof rate === "number" ? rate : DEFAULT_RATE,
      },
    });
  };

  const items: RecomputeResultItem[] = results.data?.items ?? [];
  const runAccessors = useMemo<SortAccessors<RecomputeRunItem, RunSortField>>(
    () => ({
      run: (r) => r.run_id,
      scope: (r) => t(`recompute.scope.${r.scope}`, { defaultValue: r.scope }),
      progress: (r) => ((r.total ?? 0) > 0 ? (r.done ?? 0) / (r.total ?? 1) : null),
      updated: (r) => r.finished_at ?? r.created_at,
    }),
    [t],
  );
  const sortedRuns = useSortedRows(
    runs.data?.items ?? [],
    runAccessors,
    runSort.sortBy,
    runSort.order,
  );
  const resume = (run: RecomputeRunItem) => {
    const params = run.params ?? {};
    startRun.mutate({
      body: {
        scope: run.scope as Scope,
        rule_change_id: (params.rule_change_id as string | null | undefined) ?? null,
        stale_since: (params.stale_since as string | null | undefined) ?? null,
        fields: Array.isArray(params.fields) ? (params.fields as FieldGroup[]) : [],
        sites: Array.isArray(params.sites) ? (params.sites as string[]) : [],
        reuse_cache: params.reuse_cache !== false,
        allow_model_calls: Boolean(params.allow_model_calls),
        max_per_second:
          typeof params.max_per_second === "number" ? params.max_per_second : DEFAULT_RATE,
        run_id: run.run_id,
      },
    });
  };

  const adoptSelected = async () => {
    const ok = await confirm({
      title: t("recompute.adoptConfirmTitle"),
      message: t("recompute.adoptConfirmMessage", { n: selectedIds.length }),
      confirmLabel: t("recompute.adoptConfirmLabel"),
      confirmColor: toneColor("warning"),
      danger: false,
    });
    if (!ok) return;
    const digests: Record<number, string> = {};
    for (const row of items) {
      if (selected.has(row.metadata_id) && row.digest) digests[row.metadata_id] = row.digest;
    }
    adopt.mutate({ body: { metadata_ids: selectedIds, digests } });
  };

  const total = results.data?.total ?? 0;
  const adoptable = status === "differs";

  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="md">
        <Stack gap={2}>
          <Text fw={600}>{t("recompute.title")}</Text>
          <Text size="sm" c="dimmed">
            {t("recompute.description")}
          </Text>
        </Stack>
        <Group gap="md" align="flex-end">
          <Select
            label={t("recompute.scope.label")}
            value={scope}
            onChange={(v) => setScope((v as Scope | null) ?? "all")}
            data={SCOPES.map((s) => ({
              value: s,
              label: t(`recompute.scope.${s}`),
            }))}
            allowDeselect={false}
            w={220}
          />
          {scope === "rule_change_id" && (
            <TextInput
              label={t("recompute.ruleId")}
              value={ruleId}
              onChange={(e) => setRuleId(e.currentTarget.value)}
              w={160}
            />
          )}
          {scope === "stale_since" && (
            <TextInput
              type="datetime-local"
              label={t("recompute.staleSince")}
              value={staleSince}
              onChange={(e) => setStaleSince(e.currentTarget.value)}
              w={220}
            />
          )}
          {scope === "metadata_ids" && (
            <TextInput
              label={t("recompute.ids")}
              value={idsText}
              onChange={(e) => setIdsText(e.currentTarget.value)}
              w={260}
            />
          )}
          <Stack gap={4}>
            <Text size="sm" fw={500}>
              {t("recompute.fieldGroups.label")}
            </Text>
            <EnumToggle
              multiple
              options={FIELD_GROUPS}
              value={fieldGroups}
              onChange={setFieldGroups}
              getLabel={(f) => t(`recompute.fieldGroups.${f}`)}
            />
          </Stack>
          <TagsInput
            label={t("recompute.sites.label")}
            placeholder={t("recompute.sites.placeholder")}
            value={siteKeys}
            onChange={setSiteKeys}
            w={260}
          />
          <NumberInput
            label={t("recompute.rate")}
            value={rate}
            onChange={setRate}
            min={1}
            max={200}
            w={110}
          />
          <Checkbox
            label={t("recompute.reuseCache")}
            checked={reuseCache}
            onChange={(e) => setReuseCache(e.currentTarget.checked)}
          />
          <Checkbox
            label={t("recompute.allowModel")}
            checked={allowModel}
            onChange={(e) => setAllowModel(e.currentTarget.checked)}
          />
          <Button size="sm" onClick={submit} loading={startRun.isPending}>
            {t("recompute.start")}
          </Button>
        </Group>
        <Text size="xs" c="dimmed">
          {t("recompute.narrowNote")}
        </Text>
        {allowModel && (
          <Alert variant="light" color={toneColor("warning")}>
            {t("recompute.allowModelNote")}
          </Alert>
        )}

        {runs.isError && <QueryError error={runs.error} onRetry={() => void runs.refetch()} />}
        {(runs.data?.items.length ?? 0) === 0 ? (
          runs.isError ? null : (
            <EmptyState message={t("recompute.noRuns")} />
          )
        ) : (
          <Table.ScrollContainer minWidth={640} type="native">
            <Table withRowBorders fz="sm" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  {RUN_COLUMNS.map((field) => (
                    <SortableTh
                      key={field}
                      field={field}
                      label={t(`recompute.col.${field}`)}
                      sortBy={runSort.sortBy}
                      order={runSort.order}
                      onSort={runSort.onSort}
                    />
                  ))}
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {sortedRuns.map((run) => (
                  <Table.Tr
                    key={run.run_id}
                    style={{ cursor: "pointer" }}
                    bg={run.run_id === activeRun ? "var(--mantine-color-default-hover)" : undefined}
                    onClick={() => {
                      setRunId(run.run_id);
                      setPage(1);
                    }}
                  >
                    <Table.Td>{run.run_id}</Table.Td>
                    <Table.Td>
                      {t(`recompute.scope.${run.scope}`, {
                        defaultValue: run.scope,
                      })}
                    </Table.Td>
                    <Table.Td>
                      <RunSummary run={run} />
                    </Table.Td>
                    <Table.Td>
                      {new Date(run.finished_at ?? run.created_at).toLocaleString()}
                    </Table.Td>
                    <Table.Td>
                      {resumable(run) && (
                        <Button
                          size="compact-xs"
                          variant="light"
                          loading={startRun.isPending}
                          onClick={(e) => {
                            e.stopPropagation();
                            resume(run);
                          }}
                        >
                          {t("recompute.resume")}
                        </Button>
                      )}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}

        {activeRun !== null && (
          <Stack gap="xs">
            <Group gap="md" align="flex-end" justify="space-between">
              <Group gap="md" align="flex-end">
                <EnumToggle
                  options={STATUSES}
                  value={status}
                  onChange={(next) => {
                    setStatus(next);
                    setPage(1);
                  }}
                  getLabel={(s) => t(`recompute.status.${s}`)}
                />
                <TextInput
                  label={t("recompute.fieldFilter")}
                  value={fieldFilter}
                  onChange={(e) => {
                    setFieldFilter(e.currentTarget.value);
                    setPage(1);
                  }}
                  w={160}
                />
              </Group>
              {adoptable && (
                <SelectionBar count={selectedIds.length}>
                  <Button
                    size="xs"
                    variant="light"
                    color={toneColor("warning")}
                    disabled={selectedIds.length === 0}
                    loading={adopt.isPending}
                    onClick={() => void adoptSelected()}
                  >
                    {t("recompute.adopt", { n: selectedIds.length })}
                  </Button>
                </SelectionBar>
              )}
            </Group>
            {adoptable && (
              <Text size="xs" c="dimmed">
                {t("recompute.adoptNote")}
              </Text>
            )}
            <Text size="xs" c="dimmed">
              {t("recompute.latestOnlyNote")}
            </Text>
            {results.isError && (
              <QueryError error={results.error} onRetry={() => void results.refetch()} />
            )}
            {items.length === 0 ? (
              results.isError ? null : (
                <EmptyState message={t("recompute.noResults")} />
              )
            ) : (
              <Table.ScrollContainer minWidth={640} type="native">
                <Table withRowBorders fz="sm" verticalSpacing={4}>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th w={32} />
                      {RESULT_COLUMNS.map((field) => (
                        <SortableTh
                          key={field}
                          field={field}
                          label={t(`recompute.col.${field}`)}
                          sortBy={resultSort.sortBy}
                          order={resultSort.order}
                          onSort={onResultSort}
                        />
                      ))}
                      <Table.Th w={90} />
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {items.map((row) => (
                      <Table.Tr key={row.metadata_id}>
                        <Table.Td w={32}>
                          {adoptable && (
                            <Checkbox
                              size="xs"
                              aria-label={t("recompute.selectRow", { number: row.number })}
                              checked={selected.has(row.metadata_id)}
                              onChange={() => toggleOne(row.metadata_id)}
                            />
                          )}
                        </Table.Td>
                        <Table.Td w={140}>{row.number}</Table.Td>
                        <Table.Td w={110}>
                          <Badge size="sm" variant="light" color={statusColor(row.status)}>
                            {t(`recompute.status.${row.status}`)}
                          </Badge>
                        </Table.Td>
                        <Table.Td>
                          {(row.changed_fields ?? []).length > 0
                            ? (row.changed_fields ?? [])
                                .map(
                                  (f) =>
                                    t(`recompute.fields.${f}`, {
                                      defaultValue: f,
                                    }) +
                                    ((row.spelling_only ?? []).includes(f)
                                      ? ` (${t("recompute.spellingOnly")})`
                                      : ""),
                                )
                                .join(", ")
                            : "—"}
                        </Table.Td>
                        <Table.Td w={90}>
                          <Button
                            size="compact-xs"
                            variant="light"
                            onClick={() =>
                              setOpen(open === row.metadata_id ? null : row.metadata_id)
                            }
                          >
                            {t("recompute.details")}
                          </Button>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            )}
            {open !== null && items.some((r) => r.metadata_id === open) && (
              <Paper withBorder radius="md" p="sm">
                <ResultDetail metadataId={open} />
              </Paper>
            )}
            <ListPagination
              totalPages={Math.max(1, Math.ceil(total / PAGE_SIZE))}
              page={page}
              onChange={(next) => {
                setPage(next);
                clear();
              }}
            />
          </Stack>
        )}
      </Stack>
    </Paper>
  );
}
