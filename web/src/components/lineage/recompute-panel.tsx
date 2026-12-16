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
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  recomputeAdoptMutation,
  recomputeGetResultOptions,
  recomputeListResultsOptions,
  recomputeListRunsOptions,
  recomputeListRunsQueryKey,
  recomputeStartMutation,
} from "@/client/@tanstack/react-query.gen";
import type { RecomputeRunItem } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const SCOPES = ["all", "rule_change_id", "metadata_ids"] as const;
type Scope = (typeof SCOPES)[number];
const STATUSES = ["differs", "needs_model", "failed", "same"] as const;
type Status = (typeof STATUSES)[number];
const PAGE_SIZE = 50;

function statusColor(status: string): string {
  if (status === "differs") return toneColor("warning");
  if (status === "failed") return toneColor("danger");
  if (status === "same") return toneColor("success");
  return toneColor("neutral");
}

function show(value: unknown): string {
  if (value === null || value === undefined) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

function ResultDetail({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("lineage");
  const { data } = useQuery(recomputeGetResultOptions({ path: { metadata_id: metadataId } }));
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
        <Text key={name} size="xs" style={{ wordBreak: "break-all" }}>
          <b>{name}</b>: {show(diff.stored)} → {show(diff.candidate)}
        </Text>
      ))}
      {(data.needs_model ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.needsModelSteps", { list: (data.needs_model ?? []).join(", ") })}
        </Text>
      )}
      {(data.locked_fields ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.lockedFields", { list: (data.locked_fields ?? []).join(", ") })}
        </Text>
      )}
      {(data.raw_only_sites ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("recompute.rawOnlySites", { list: (data.raw_only_sites ?? []).join(", ") })}
        </Text>
      )}
    </Stack>
  );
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
  const [scope, setScope] = useState<Scope>("all");
  const [ruleId, setRuleId] = useState("");
  const [idsText, setIdsText] = useState("");
  const [allowModel, setAllowModel] = useState(false);
  const [rate, setRate] = useState<number | string>(10);
  const [runId, setRunId] = useState<string | null>(null);
  const [status, setStatus] = useState<Status>("differs");
  const [fieldFilter, setFieldFilter] = useState("");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const [open, setOpen] = useState<number | null>(null);

  const runs = useQuery({ ...recomputeListRunsOptions(), refetchInterval: 5000 });
  const activeRun = runId ?? runs.data?.items[0]?.run_id ?? null;
  const results = useQuery({
    ...recomputeListResultsOptions({
      path: { run_id: activeRun ?? "" },
      query: {
        status,
        field: fieldFilter.trim() || undefined,
        page,
        page_size: PAGE_SIZE,
      },
    }),
    enabled: activeRun !== null,
  });

  const startRun = useMutation({
    ...recomputeStartMutation(),
    onSuccess: () => {
      notifications.show({ color: notificationColor("success"), message: t("recompute.started") });
      void queryClient.invalidateQueries({ queryKey: recomputeListRunsQueryKey() });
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
        message: t("recompute.adopted", { n: data.submitted, skipped: data.skipped?.length ?? 0 }),
      });
      setSelected(new Set());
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
        metadata_ids: scope === "metadata_ids" ? ids : [],
        allow_model_calls: allowModel,
        max_per_second: typeof rate === "number" ? rate : 10,
      },
    });
  };

  const items = results.data?.items ?? [];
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
            data={SCOPES.map((s) => ({ value: s, label: t(`recompute.scope.${s}`) }))}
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
          {scope === "metadata_ids" && (
            <TextInput
              label={t("recompute.ids")}
              value={idsText}
              onChange={(e) => setIdsText(e.currentTarget.value)}
              w={260}
            />
          )}
          <NumberInput
            label={t("recompute.rate")}
            value={rate}
            onChange={setRate}
            min={1}
            max={200}
            w={110}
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
        {allowModel && (
          <Alert variant="light" color={toneColor("warning")}>
            {t("recompute.allowModelNote")}
          </Alert>
        )}

        {(runs.data?.items.length ?? 0) === 0 ? (
          <EmptyState message={t("recompute.noRuns")} />
        ) : (
          <Table.ScrollContainer minWidth={640} type="native">
            <Table withRowBorders fz="sm" highlightOnHover>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("recompute.col.run")}</Table.Th>
                  <Table.Th>{t("recompute.col.scope")}</Table.Th>
                  <Table.Th>{t("recompute.col.progress")}</Table.Th>
                  <Table.Th>{t("recompute.col.updated")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {runs.data?.items.map((run) => (
                  <Table.Tr
                    key={run.run_id}
                    style={{ cursor: "pointer" }}
                    bg={run.run_id === activeRun ? "var(--mantine-color-default-hover)" : undefined}
                    onClick={() => {
                      setRunId(run.run_id);
                      setPage(1);
                      setSelected(new Set());
                    }}
                  >
                    <Table.Td>{run.run_id}</Table.Td>
                    <Table.Td>
                      {t(`recompute.scope.${run.scope}`, { defaultValue: run.scope })}
                    </Table.Td>
                    <Table.Td>
                      <RunSummary run={run} />
                    </Table.Td>
                    <Table.Td>{run.finished_at ?? run.created_at}</Table.Td>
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
                    setSelected(new Set());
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
                <Button
                  size="xs"
                  variant="light"
                  color={toneColor("warning")}
                  disabled={selected.size === 0}
                  loading={adopt.isPending}
                  onClick={() => adopt.mutate({ body: { metadata_ids: [...selected] } })}
                >
                  {t("recompute.adopt", { n: selected.size })}
                </Button>
              )}
            </Group>
            {adoptable && (
              <Text size="xs" c="dimmed">
                {t("recompute.adoptNote")}
              </Text>
            )}
            {items.length === 0 ? (
              <EmptyState message={t("recompute.noResults")} />
            ) : (
              <Table.ScrollContainer minWidth={640} type="native">
                <Table withRowBorders fz="sm" verticalSpacing={4}>
                  <Table.Tbody>
                    {items.map((row) => (
                      <Table.Tr key={row.metadata_id}>
                        <Table.Td w={32}>
                          {adoptable && (
                            <Checkbox
                              size="xs"
                              checked={selected.has(row.metadata_id)}
                              onChange={(e) => {
                                const next = new Set(selected);
                                if (e.currentTarget.checked) next.add(row.metadata_id);
                                else next.delete(row.metadata_id);
                                setSelected(next);
                              }}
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
                            ? (row.changed_fields ?? []).join(", ")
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
              onChange={setPage}
            />
          </Stack>
        )}
      </Stack>
    </Paper>
  );
}
