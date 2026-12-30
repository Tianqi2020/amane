import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Group,
  NumberInput,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { useTranslation } from "react-i18next";
import { lineageRescrapeMutation, lineageTraceMutation } from "@/client/@tanstack/react-query.gen";
import type {
  LineageSelfCheckIssue,
  LineageTraceRequest,
  LineageTraceResponse,
  LineageTraceRow,
} from "@/client/types.gen";
import { BARRED_VERDICTS, useLineageLabels } from "@/components/metadata/lineage-labels";
import { EmptyState } from "@/components/common/empty-state";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { SortableTh } from "@/components/common/sortable-th";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const PRESETS = [
  "barred",
  "disputed",
  "durationFar",
  "everAffected",
  "productMismatch",
  "lockedBarred",
  "selfcheck",
] as const;

const optStr = z.string().optional().catch(undefined);
const optBool = z.coerce.boolean().optional().catch(undefined);

// (fork) 「来源追溯」: 数据页的分页 (`/data?tab=lineage`).
// 查询提交后的条件写进地址: 打开带参数的地址会自动按参数查询, 后退 / 刷新后结果还在.
// run = "query" 为手填条件, 其余为预设名; 输入中的草稿不进地址. 地址参数的定义在这里, 由数据页并进自己的 search.
export const lineageSearchSchema = z.object({
  run: z
    .enum(["query", ...PRESETS])
    .optional()
    .catch(undefined),
  numbers: optStr,
  site: optStr,
  field: optStr,
  verdict: optStr,
  duration: optStr,
  since: optStr,
  until: optStr,
  payload: optStr,
  pm: optBool,
  ea: optBool,
  lb: optBool,
  limit: z.coerce.number().int().min(1).max(20000).optional().catch(undefined),
});
export type LineageSearch = z.infer<typeof lineageSearchSchema>;
const SEARCH_KEYS = [
  "run",
  "numbers",
  "site",
  "field",
  "verdict",
  "duration",
  "since",
  "until",
  "payload",
  "pm",
  "ea",
  "lb",
  "limit",
] as const;
/** 固定键序的查询键, 用来判断地址变化是否就是本页刚提交的. */
const searchKeyOf = (q: LineageSearch) => JSON.stringify(SEARCH_KEYS.map((k) => q[k] ?? null));

type Preset = (typeof PRESETS)[number];

const ROW_SORT_KEYS = ["number", "field", "value", "source", "verdict", "judgedAt"] as const;
type RowSortKey = (typeof ROW_SORT_KEYS)[number];
const ISSUE_SORT_KEYS = ["number", "field", "issue", "detail"] as const;
type IssueSortKey = (typeof ISSUE_SORT_KEYS)[number];
const ISSUE_ACCESSORS: SortAccessors<LineageSelfCheckIssue, IssueSortKey> = {
  number: (i) => i.number,
  field: (i) => i.field,
  issue: (i) => i.kind,
  detail: (i) => i.detail,
};

const PRESET_BODY: Record<Preset, Partial<LineageTraceRequest>> = {
  barred: { verdicts: ["excluded", "held"] },
  disputed: { verdicts: ["disputed"] },
  durationFar: { duration_relations: ["far"] },
  everAffected: { ever_affected: true },
  productMismatch: { product_mismatch: true },
  lockedBarred: { locked_barred: true },
  selfcheck: { selfcheck: true },
};

const VERDICT_OPTIONS = [
  "accepted",
  "excluded",
  "held",
  "disputed",
  "demoted",
  "released",
  "skipped",
];
const DURATION_OPTIONS = ["match", "near", "far", "none"];

function split(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function shown(value: unknown): string {
  if (value == null) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

function toTsv(rows: LineageTraceResponse["rows"]): string {
  const head = [
    "number",
    "field",
    "item",
    "value",
    "origin",
    "source",
    "verdict",
    "basis",
    "judged_at",
    "written_at",
    "superseded_at",
  ];
  const lines = rows.map((r) =>
    [
      r.number,
      r.field,
      r.item_index,
      shown(r.value).replace(/[\t\r\n]+/g, " "),
      r.origin,
      r.source_key ?? "",
      r.verdict ?? "",
      r.basis ?? "",
      r.judged_at,
      r.written_at,
      r.superseded_at ?? "",
    ].join("\t"),
  );
  return [head.join("\t"), ...lines].join("\n");
}

const bodyFromSearch = (q: LineageSearch): LineageTraceRequest => {
  const lim = q.limit ?? 1000;
  if (q.run != null && q.run !== "query") return { limit: lim, ...PRESET_BODY[q.run] };
  return {
    numbers: split(q.numbers ?? ""),
    sites: split(q.site ?? ""),
    fields: split(q.field ?? ""),
    verdicts: q.verdict ? [q.verdict] : [],
    duration_relations: q.duration ? [q.duration] : [],
    since: q.since || null,
    until: q.until || null,
    payload_sha256: q.payload || null,
    product_mismatch: q.pm === true,
    ever_affected: q.ea === true,
    locked_barred: q.lb === true,
    limit: lim,
  };
};

/** 页头与分页切换由数据页统一渲染; 地址的读写经 props, 本组件不绑定具体路由. */
export function LineagePanel({
  search,
  onSearchChange,
}: {
  search: LineageSearch;
  /** 提交查询时整体替换地址里的查询条件 (replace, 不新增历史). */
  onSearchChange: (q: LineageSearch) => void;
}) {
  const { t } = useTranslation("lineage");
  const labels = useLineageLabels();
  const presetLabels: Record<Preset, string> = {
    barred: t("preset.barred"),
    disputed: t("preset.disputed"),
    durationFar: t("preset.durationFar"),
    everAffected: t("preset.everAffected"),
    productMismatch: t("preset.productMismatch"),
    lockedBarred: t("preset.lockedBarred"),
    selfcheck: t("preset.selfcheck"),
  };
  const [numbers, setNumbers] = useState("");
  const [site, setSite] = useState("");
  const [field, setField] = useState("");
  const [verdict, setVerdict] = useState<string | null>(null);
  const [duration, setDuration] = useState<string | null>(null);
  const [since, setSince] = useState("");
  const [until, setUntil] = useState("");
  const [payload, setPayload] = useState("");
  const [productMismatch, setProductMismatch] = useState(false);
  const [everAffected, setEverAffected] = useState(false);
  const [lockedBarred, setLockedBarred] = useState(false);
  const [limit, setLimit] = useState<number | string>(1000);
  const [result, setResult] = useState<LineageTraceResponse | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  /** 本页自己提交的查询键: 地址变化若是自己写的就不重复查询. */
  const ranKey = useRef<string | null>(null);

  const trace = useMutation({
    ...lineageTraceMutation(),
    onSuccess: (data) => {
      setResult(data);
      setSelected(new Set(Object.keys(data.suspect_sites)));
    },
    onError: (error) =>
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("error")),
      }),
  });
  const rescrape = useMutation({
    ...lineageRescrapeMutation(),
    onSuccess: (data) =>
      notifications.show({
        color: notificationColor("submitted"),
        message: t("rescrape.done", { n: data.submitted }),
      }),
    onError: (error) =>
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("error")),
      }),
  });

  /** 提交: 条件写进地址 (replace), 再发请求. */
  const submit = (q: LineageSearch) => {
    ranKey.current = searchKeyOf(q);
    onSearchChange(q);
    trace.mutate({ body: bodyFromSearch(q) });
  };

  const run = () => {
    submit({
      run: "query",
      numbers: numbers || undefined,
      site: site || undefined,
      field: field || undefined,
      verdict: verdict || undefined,
      duration: duration || undefined,
      since: since || undefined,
      until: until || undefined,
      payload: payload || undefined,
      pm: productMismatch || undefined,
      ea: everAffected || undefined,
      lb: lockedBarred || undefined,
      limit: Number(limit) !== 1000 && Number(limit) > 0 ? Number(limit) : undefined,
    });
  };

  const preset = (name: Preset) => {
    setNumbers("");
    setSite("");
    setField("");
    setVerdict(null);
    setDuration(null);
    const lim = Number(limit);
    submit({ run: name, limit: lim !== 1000 && lim > 0 ? lim : undefined });
  };

  // 打开带参数的地址 / 后退到上一次查询: 用地址里的条件回填输入并自动查询.
  const searchKey = searchKeyOf(search);
  /* oxlint-disable react/exhaustive-effect-dependencies, react-hooks/exhaustive-deps --
   * 只在地址 (查询键) 变化时回填并查询; 其余值取自同一次渲染的 search.
   */
  useEffect(() => {
    if (search.run == null || ranKey.current === searchKey) return;
    ranKey.current = searchKey;
    setNumbers(search.numbers ?? "");
    setSite(search.site ?? "");
    setField(search.field ?? "");
    setVerdict(search.verdict ?? null);
    setDuration(search.duration ?? null);
    setSince(search.since ?? "");
    setUntil(search.until ?? "");
    setPayload(search.payload ?? "");
    setProductMismatch(search.pm === true);
    setEverAffected(search.ea === true);
    setLockedBarred(search.lb === true);
    setLimit(search.limit ?? 1000);
    trace.mutate({ body: bodyFromSearch(search) });
  }, [searchKey]);
  /* oxlint-enable react/exhaustive-effect-dependencies, react-hooks/exhaustive-deps */

  const numbersInResult = useMemo(() => Object.keys(result?.suspect_sites ?? {}), [result]);

  // 两张结果表都是一次取全的查询结果, 前端排序; 状态不进地址 (地址只记查询条件, 提交时整体替换)
  const rowSort = useLocalSort("lineage.rows", ROW_SORT_KEYS);
  const issueSort = useLocalSort("lineage.issues", ISSUE_SORT_KEYS);
  const rowAccessors = useMemo<SortAccessors<LineageTraceRow, RowSortKey>>(
    () => ({
      number: (r) => r.number,
      field: (r) => r.field,
      value: (r) => shown(r.value),
      source: (r) => (r.origin === "site" ? (r.source_key ?? "") : labels.origin(r.origin)),
      verdict: (r) => (r.verdict ? labels.verdict(r.verdict) : null),
      judgedAt: (r) => r.judged_at,
    }),
    [labels],
  );
  const sortedRows = useSortedRows(result?.rows ?? [], rowAccessors, rowSort.sortBy, rowSort.order);
  const sortedIssues = useSortedRows(
    result?.issues ?? [],
    ISSUE_ACCESSORS,
    issueSort.sortBy,
    issueSort.order,
  );

  const download = () => {
    if (!result) return;
    const blob = new Blob([toTsv(result.rows)], { type: "text/tab-separated-values" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "lineage-trace.tsv";
    a.click();
    URL.revokeObjectURL(url);
  };

  const doRescrape = () => {
    if (!result) return;
    const suspects: Record<string, string[]> = {};
    for (const number of selected) suspects[number] = result.suspect_sites[number] ?? [];
    const title = t("rescrape.button", { n: selected.size });
    void confirm({
      title,
      message: t("rescrape.confirm", { n: selected.size }),
      confirmLabel: title,
      danger: false,
    }).then((ok) => {
      if (ok) rescrape.mutate({ body: { suspects } });
    });
  };

  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Text size="sm" c="dimmed">
            {t("description")}
          </Text>
        }
      />

      <Stack gap={4}>
        <Text size="xs" c="dimmed">
          {t("presetsLabel")}
        </Text>
        <Button.Group w="max-content" maw="100%" style={{ flexWrap: "wrap" }}>
          {PRESETS.map((name) => (
            <Button key={name} size="compact-sm" variant="default" onClick={() => preset(name)}>
              {presetLabels[name]}
            </Button>
          ))}
        </Button.Group>
      </Stack>

      <Group align="flex-end" gap="sm">
        <TextInput
          label={t("filter.numbers")}
          value={numbers}
          onChange={(e) => setNumbers(e.currentTarget.value)}
        />
        <TextInput
          label={t("filter.site")}
          value={site}
          onChange={(e) => setSite(e.currentTarget.value)}
        />
        <TextInput
          label={t("filter.field")}
          value={field}
          onChange={(e) => setField(e.currentTarget.value)}
        />
        <Select
          label={t("filter.verdict")}
          data={VERDICT_OPTIONS.map((v) => ({ value: v, label: labels.verdict(v) }))}
          value={verdict}
          onChange={setVerdict}
          clearable
        />
        <Select
          label={t("filter.duration")}
          data={DURATION_OPTIONS.map((v) => ({
            value: v,
            label: t(`durationRelation.${v as "match"}`),
          }))}
          value={duration}
          onChange={setDuration}
          clearable
        />
        <TextInput
          label={t("filter.since")}
          placeholder="2026-12-01"
          value={since}
          onChange={(e) => setSince(e.currentTarget.value)}
        />
        <TextInput
          label={t("filter.until")}
          value={until}
          onChange={(e) => setUntil(e.currentTarget.value)}
        />
        <TextInput
          label={t("filter.payload")}
          value={payload}
          onChange={(e) => setPayload(e.currentTarget.value)}
        />
        <NumberInput
          label={t("filter.limit")}
          value={limit}
          onChange={setLimit}
          min={1}
          max={20000}
          w={110}
        />
      </Group>
      <Group gap="md" justify="space-between" align="flex-end">
        <Group gap="md">
          <Checkbox
            label={t("filter.productMismatch")}
            checked={productMismatch}
            onChange={(e) => setProductMismatch(e.currentTarget.checked)}
          />
          <Checkbox
            label={t("filter.everAffected")}
            checked={everAffected}
            onChange={(e) => setEverAffected(e.currentTarget.checked)}
          />
          <Checkbox
            label={t("filter.lockedBarred")}
            checked={lockedBarred}
            onChange={(e) => setLockedBarred(e.currentTarget.checked)}
          />
        </Group>
        <Button size="sm" onClick={() => run()} loading={trace.isPending}>
          {t("run")}
        </Button>
      </Group>

      {result && result.issues.length > 0 && (
        <Table.ScrollContainer minWidth={640} type="native">
          <Table withRowBorders fz="sm">
            <Table.Thead>
              <Table.Tr>
                <SortableTh field="number" label={t("col.number")} {...issueSort} />
                <SortableTh field="field" label={t("col.field")} {...issueSort} />
                <SortableTh field="issue" label={t("col.issue")} {...issueSort} />
                <SortableTh field="detail" label={t("col.detail")} {...issueSort} />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {sortedIssues.map((i, idx) => (
                <Table.Tr key={`${i.number}-${i.kind}-${i.field ?? ""}-${idx}`}>
                  <Table.Td>{i.number}</Table.Td>
                  <Table.Td>{i.field ?? "—"}</Table.Td>
                  <Table.Td>
                    {t(`issueKind.${i.kind as "unsourced"}`, { defaultValue: i.kind })}
                  </Table.Td>
                  <Table.Td>{i.detail}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}

      {result && result.rows.length > 0 && (
        <Stack gap="xs">
          <Group justify="space-between">
            <Text size="sm">
              {t("summary", { rows: result.rows.length, movies: numbersInResult.length })}
              {result.truncated ? ` ${t("truncated")}` : ""}
            </Text>
            <Group gap="xs">
              <Button size="xs" variant="default" onClick={download}>
                {t("exportTsv")}
              </Button>
              <Button
                size="xs"
                variant="light"
                color={toneColor("warning")}
                disabled={selected.size === 0}
                loading={rescrape.isPending}
                onClick={doRescrape}
              >
                {t("rescrape.button", { n: selected.size })}
              </Button>
            </Group>
          </Group>
          <Alert variant="light" color={toneColor("neutral")}>
            {t("rescrape.note")}
          </Alert>
          <Table.ScrollContainer minWidth={760} type="native">
            <Table withRowBorders fz="sm" verticalSpacing={4}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th />
                  <SortableTh field="number" label={t("col.number")} {...rowSort} />
                  <SortableTh field="field" label={t("col.field")} {...rowSort} />
                  <SortableTh field="value" label={t("col.value")} {...rowSort} />
                  <SortableTh field="source" label={t("col.source")} {...rowSort} />
                  <SortableTh field="verdict" label={t("col.verdict")} {...rowSort} />
                  <SortableTh field="judgedAt" label={t("col.judgedAt")} {...rowSort} />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {sortedRows.map((r) => (
                  <Table.Tr key={r.id}>
                    <Table.Td>
                      <Checkbox
                        size="xs"
                        checked={selected.has(r.number)}
                        disabled={!result.suspect_sites[r.number]}
                        onChange={(e) => {
                          const next = new Set(selected);
                          if (e.currentTarget.checked) next.add(r.number);
                          else next.delete(r.number);
                          setSelected(next);
                        }}
                      />
                    </Table.Td>
                    <Table.Td>{r.number}</Table.Td>
                    <Table.Td>
                      {r.field}
                      {r.item_index > 0 ? ` #${r.item_index + 1}` : ""}
                    </Table.Td>
                    <Table.Td style={{ maxWidth: 360, wordBreak: "break-all" }}>
                      {shown(r.value)}
                    </Table.Td>
                    <Table.Td>
                      {r.origin === "site" ? (r.source_key ?? "—") : labels.origin(r.origin)}
                      {r.superseded_at ? ` ${t("superseded")}` : ""}
                    </Table.Td>
                    <Table.Td>
                      {r.verdict && (
                        <Badge
                          size="sm"
                          variant="light"
                          color={
                            BARRED_VERDICTS.has(r.verdict)
                              ? toneColor("danger")
                              : r.verdict === "skipped"
                                ? toneColor("neutral")
                                : toneColor("success")
                          }
                        >
                          {labels.verdict(r.verdict)}
                        </Badge>
                      )}
                      {r.later_verdicts.length > 0
                        ? ` → ${r.later_verdicts.map(labels.verdict).join("/")}`
                        : ""}
                    </Table.Td>
                    <Table.Td>{r.judged_at}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </Stack>
      )}
      {result && result.rows.length === 0 && result.issues.length === 0 && (
        <EmptyState message={t("empty")} />
      )}
    </Stack>
  );
}
