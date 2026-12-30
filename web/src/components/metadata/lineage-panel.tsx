import {
  Alert,
  Anchor,
  Badge,
  Box,
  Button,
  Card,
  Collapse,
  Group,
  HoverCard,
  Stack,
  Table,
  Text,
  Title,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  lineageChooseSourceMutation,
  lineageMovieOptions,
} from "@/client/@tanstack/react-query.gen";
import type { CastChangeItem, LineageFieldSource } from "@/client/types.gen";
import { SortableTh } from "@/components/common/sortable-th";
import { CastChangesTable, CastSection } from "@/components/lineage/cast-changes-table";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { BARRED_VERDICTS, useLineageLabels } from "./lineage-labels";

function shown(value: unknown): string {
  if (value == null) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

const PANEL_SORT_KEYS = ["field", "value", "source", "verdict"] as const;
type PanelSortKey = (typeof PANEL_SORT_KEYS)[number];

/** (fork) 演员行: 支持她的来源数, 悬停列站名、写法和链接 (写法与链接取自名单改动记录). */
function Supporters({ row, changes }: { row: LineageFieldSource; changes: CastChangeItem[] }) {
  const { t } = useTranslation("lineage");
  // 改名 / 改连接的行不带来源清单: 取这个人最近一条带清单的名单行.
  const listed = changes.findLast(
    (c) => c.track === "cast" && c.person === row.value && (c.listings ?? []).length > 0,
  );
  const listings = listed?.listings ?? [];
  const sites = [...new Set([...(row.supporters ?? []), ...listings.map((l) => l.site)])];
  if (sites.length === 0) return null;
  return (
    <HoverCard position="bottom-start" withArrow shadow="md" width={320}>
      <HoverCard.Target>
        <Badge ml={6} size="sm" variant="light" color="gray" style={{ cursor: "default" }}>
          {t("cast.supporters", { n: sites.length })}
        </Badge>
      </HoverCard.Target>
      <HoverCard.Dropdown>
        <Stack gap={4} style={{ wordBreak: "break-all" }}>
          {sites.map((site) => {
            const listing = listings.find((l) => l.site === site);
            return (
              <Text key={site} size="xs">
                {listing?.url ? (
                  <Anchor size="xs" href={listing.url} target="_blank" rel="noreferrer">
                    {site}
                  </Anchor>
                ) : (
                  site
                )}
                {listing ? ` ${listing.written}` : ""}
              </Text>
            );
          })}
        </Stack>
      </HoverCard.Dropdown>
    </HoverCard>
  );
}

/** 影片详情「字段来源」: 每个字段、每张图的来源站、判定和依据; 悬停看依据. */
export function LineagePanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("lineage");
  const labels = useLineageLabels();
  const [open, setOpen] = useState(false);
  const queryClient = useQueryClient();
  const sort = useLocalSort("lineage.panel", PANEL_SORT_KEYS);
  // 提示与分歧卡片不能藏在折叠里: 一直查 (只读、很轻), 表格才跟着展开.
  const { data, isLoading } = useQuery({
    ...lineageMovieOptions({ path: { metadata_id: metadataId } }),
    retry: false,
  });
  const choose = useMutation({
    ...lineageChooseSourceMutation(),
    onSuccess: (_data, vars) => {
      notifications.show({
        color: "teal",
        message: t("choose.done", { field: vars.body?.field, site: vars.body?.site }),
      });
      // 值、来源与锁定都变了: 详情与列表一并刷新.
      void queryClient.invalidateQueries();
    },
    onError: () => notifications.show({ color: "red", message: t("choose.failed") }),
  });
  // 字段表一次取全 (嵌在详情页里的小表): 前端排序, 按显示出来的文字排
  const accessors = useMemo<SortAccessors<LineageFieldSource, PanelSortKey>>(
    () => ({
      field: (row) => row.field,
      value: (row) => shown(row.value),
      source: (row) => (row.origin === "site" ? (row.source_key ?? "") : labels.origin(row.origin)),
      verdict: (row) => (row.verdict ? labels.verdict(row.verdict) : null),
    }),
    [labels],
  );
  const fields = useSortedRows(data?.fields ?? [], accessors, sort.sortBy, sort.order);
  const castChanges = data?.cast_changes ?? [];
  const pick = (field: string, site: string, keepLocked: boolean) =>
    choose.mutate({
      path: { metadata_id: metadataId },
      body: { field, site, keep_locked: keepLocked },
    });

  const cards = data && (data.issues.length > 0 || data.disagreements.length > 0) && (
    <Stack gap="xs" mb="sm">
      {data.issues.map((issue) => (
        <Alert
          key={`issue-${issue.field}`}
          color="red"
          title={t("issue.title", { field: issue.field })}
        >
          <Text size="sm">
            {t("issue.body", {
              site: issue.source_key ?? "—",
              verdict: labels.verdict(issue.verdict ?? ""),
            })}
          </Text>
          <Group gap="xs" mt="xs">
            {issue.alternatives.map((site) => (
              <Button
                key={site}
                size="compact-xs"
                variant="light"
                loading={choose.isPending}
                onClick={() => pick(issue.field, site, false)}
              >
                {t("issue.useSite", { site })}
              </Button>
            ))}
            <Text size="xs" c="dimmed">
              {t("issue.unlockHint")}
            </Text>
          </Group>
        </Alert>
      ))}
      {data.disagreements.map((d) => (
        <Alert
          key={`dis-${d.field}`}
          color="yellow"
          title={t("disagree.title", { field: d.field })}
        >
          <Text size="sm" style={{ wordBreak: "break-all" }}>
            {t("disagree.body", {
              chosen: d.chosen_source ?? "—",
              majority: shown((d.majority as { value?: unknown } | null)?.value),
            })}
          </Text>
          <Text size="xs" c="dimmed" mt={4}>
            {t("disagree.lockNote")}
          </Text>
          <Group gap="xs" mt="xs">
            {d.candidate_sites.map((site) => (
              <Button
                key={site}
                size="compact-xs"
                variant="light"
                color="yellow"
                loading={choose.isPending}
                onClick={() => pick(d.field, site, true)}
              >
                {t("disagree.useSite", { site })}
              </Button>
            ))}
          </Group>
        </Alert>
      ))}
    </Stack>
  );

  return (
    <Card withBorder radius="md" p="md">
      {cards}
      <Group
        justify="space-between"
        style={{ cursor: "pointer" }}
        onClick={() => setOpen((v) => !v)}
      >
        <Title order={5}>{t("panel.title")}</Title>
        <Text size="sm" c="dimmed">
          {open ? t("panel.hide") : t("panel.show")}
        </Text>
      </Group>
      <Collapse expanded={open}>
        {isLoading && (
          <Text size="sm" c="dimmed" mt="sm">
            {t("panel.loading")}
          </Text>
        )}
        {data && data.fields.length === 0 && (
          <Text size="sm" c="dimmed" mt="sm">
            {t("panel.empty")}
          </Text>
        )}
        {data && data.fields.length > 0 && (
          <Table mt="sm" withRowBorders verticalSpacing={4} fz="sm">
            <Table.Thead>
              <Table.Tr>
                <SortableTh field="field" label={t("col.field")} {...sort} />
                <SortableTh field="value" label={t("col.value")} {...sort} />
                <SortableTh field="source" label={t("col.source")} {...sort} />
                <SortableTh field="verdict" label={t("col.verdict")} {...sort} />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {fields.map((row) => (
                <Table.Tr key={`${row.field}-${row.group ?? ""}-${row.item_index}`}>
                  <Table.Td>
                    {row.field}
                    {row.group ? ` · ${row.group}` : ""}
                    {row.item_index > 0 ? ` #${row.item_index + 1}` : ""}
                  </Table.Td>
                  <Table.Td style={{ maxWidth: 360, wordBreak: "break-all" }}>
                    {shown(row.value)}
                    {row.field === "actors" && <Supporters row={row} changes={castChanges} />}
                  </Table.Td>
                  <Table.Td>
                    <Tooltip label={row.basis ?? t("panel.noBasis")} withArrow>
                      <span>
                        {row.origin === "site"
                          ? (row.source_key ?? "—")
                          : labels.origin(row.origin)}
                      </span>
                    </Tooltip>
                    {row.locked && (
                      <Badge ml={6} size="xs" variant="light" color="gray">
                        {t("panel.locked")}
                      </Badge>
                    )}
                  </Table.Td>
                  <Table.Td>
                    {row.verdict && (
                      <Badge
                        size="sm"
                        variant="light"
                        color={
                          BARRED_VERDICTS.has(row.verdict)
                            ? "red"
                            : row.verdict === "demoted"
                              ? "yellow"
                              : "teal"
                        }
                      >
                        {labels.verdict(row.verdict)}
                      </Badge>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        )}
      </Collapse>
      {castChanges.length > 0 && (
        <Box mt="md">
          <CastSection title={t("cast.movieTitle", { n: castChanges.length })}>
            <CastChangesTable items={castChanges.toReversed()} />
          </CastSection>
        </Box>
      )}
    </Card>
  );
}
