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
import { createFileRoute } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { lineageRescrapeMutation, lineageTraceMutation } from "@/client/@tanstack/react-query.gen";
import type { LineageTraceRequest, LineageTraceResponse } from "@/client/types.gen";
import { BARRED_VERDICTS, useLineageLabels } from "@/components/metadata/lineage-labels";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";

export const Route = createFileRoute("/lineage")({
  component: LineagePage,
});

const PRESETS = [
  "barred",
  "disputed",
  "durationFar",
  "everAffected",
  "productMismatch",
  "lockedBarred",
  "selfcheck",
] as const;
type Preset = (typeof PRESETS)[number];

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

function LineagePage() {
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

  const run = (extra: Partial<LineageTraceRequest> = {}) => {
    trace.mutate({
      body: {
        numbers: split(numbers),
        sites: split(site),
        fields: split(field),
        verdicts: verdict ? [verdict] : [],
        duration_relations: duration ? [duration] : [],
        since: since || null,
        until: until || null,
        payload_sha256: payload || null,
        product_mismatch: productMismatch,
        ever_affected: everAffected,
        locked_barred: lockedBarred,
        limit: Number(limit) || 1000,
        ...extra,
      },
    });
  };

  const preset = (name: Preset) => {
    setNumbers("");
    setSite("");
    setField("");
    setVerdict(null);
    setDuration(null);
    trace.mutate({ body: { limit: Number(limit) || 1000, ...PRESET_BODY[name] } });
  };

  const numbersInResult = useMemo(() => Object.keys(result?.suspect_sites ?? {}), [result]);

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
    rescrape.mutate({ body: { suspects } });
  };

  return (
    <Stack gap="md">
      <PageHeader title={t("title")} description={t("description")} />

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
          data={DURATION_OPTIONS}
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
                <Table.Th>{t("col.number")}</Table.Th>
                <Table.Th>{t("col.field")}</Table.Th>
                <Table.Th>{t("col.issue")}</Table.Th>
                <Table.Th>{t("col.detail")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {result.issues.map((i, idx) => (
                <Table.Tr key={`${i.number}-${i.kind}-${i.field ?? ""}-${idx}`}>
                  <Table.Td>{i.number}</Table.Td>
                  <Table.Td>{i.field ?? "—"}</Table.Td>
                  <Table.Td>{i.kind}</Table.Td>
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
                  <Table.Th>{t("col.number")}</Table.Th>
                  <Table.Th>{t("col.field")}</Table.Th>
                  <Table.Th>{t("col.value")}</Table.Th>
                  <Table.Th>{t("col.source")}</Table.Th>
                  <Table.Th>{t("col.verdict")}</Table.Th>
                  <Table.Th>{t("col.judgedAt")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {result.rows.map((r) => (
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
                      {r.later_verdicts.length > 0 ? ` → ${r.later_verdicts.join("/")}` : ""}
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
