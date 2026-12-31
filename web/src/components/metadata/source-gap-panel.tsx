// (fork) 影片详情「暂时找不到」: 缺的项每个站什么时间、怎么问的、得到什么, 图片地址的下载记录, 下次什么时候再试.
import { Anchor, Badge, Button, Card, Group, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import {
  getSourceGapsOptions,
  getSourceGapsQueryKey,
  retrySourceGapsMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  CompletenessEntry,
  CompletenessItem,
  SourceGapItem,
  SourceGapSite,
} from "@/client/types.gen";
import { SortableTh } from "@/components/common/sortable-th";
import { CompletenessDetail } from "@/components/media/completeness-detail";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";

const SITE_SORT_KEYS = ["site", "outcome", "at"] as const;
type SiteSortKey = (typeof SITE_SORT_KEYS)[number];

/** 完整度全是「有」的片没有可列的项; 没给完整度时照常请求. */
function mayHaveGaps(entries: CompletenessEntry[] | undefined): boolean {
  return entries === undefined || entries.some((entry) => entry.state !== "present");
}

export function useSourceGaps(metadataId: number, entries?: CompletenessEntry[]) {
  const enabled = mayHaveGaps(entries);
  const query = useQuery({
    ...getSourceGapsOptions({ path: { metadata_id: metadataId } }),
    retry: false,
    enabled,
  });
  // 停用时缓存里可能还有补齐之前的旧记录, 不再显示
  return { data: enabled ? query.data : undefined };
}

function when(value: string | null | undefined): string {
  return value ? new Date(value).toLocaleString() : "-";
}

/** 一项缺在哪的一句话, 给完整度徽标的悬停和本面板用. */
export function useGapNote() {
  const { t } = useTranslation("metadata");
  return (gap: SourceGapItem): string => {
    const parts: string[] = [];
    if (gap.state === "failed") parts.push(t("sourceGaps.note.failed"));
    else if (gap.kind === "dead_urls") parts.push(t("sourceGaps.note.deadUrls"));
    else parts.push(t("sourceGaps.note.noUrl"));
    if (gap.unasked.length > 0)
      parts.push(t("sourceGaps.note.unasked", { sites: gap.unasked.join(", ") }));
    if (gap.next_retry_at) parts.push(t("sourceGaps.note.next", { time: when(gap.next_retry_at) }));
    return parts.join("; ");
  };
}

/** 完整度清单接上逐项说明 (与面板同一份查询, 只发一次请求). */
export function SourceGapCompleteness({
  metadataId,
  entries,
  onOpenRecords,
}: {
  metadataId: number;
  entries: CompletenessEntry[];
  onOpenRecords: () => void;
}) {
  const { data } = useSourceGaps(metadataId, entries);
  const note = useGapNote();
  const notes = Object.fromEntries((data?.items ?? []).map((gap) => [gap.item, note(gap)]));
  return <CompletenessDetail entries={entries} notes={notes} onOpenRecords={onOpenRecords} />;
}

/** 一个再试按钮自带一份提交状态: 转圈只跟自己这一个. */
function RetryButton({
  metadataId,
  items,
  label,
  ariaLabel,
}: {
  metadataId: number;
  items: CompletenessItem[] | null;
  label: string;
  ariaLabel?: string;
}) {
  const { t } = useTranslation("metadata");
  const retry = useAppMutation({
    mutationOptions: retrySourceGapsMutation(),
    invalidates: [getSourceGapsQueryKey({ path: { metadata_id: metadataId } })],
  });

  async function onRetry() {
    const ok = await confirm({
      title: t("sourceGaps.retry"),
      message: t("sourceGaps.retryConfirm"),
      confirmLabel: t("sourceGaps.retry"),
      danger: false,
    });
    if (ok) retry.mutate({ path: { metadata_id: metadataId }, body: { items } });
  }

  return (
    <Button
      size="compact-xs"
      variant="default"
      aria-label={ariaLabel}
      loading={retry.isPending}
      onClick={() => void onRetry()}
    >
      {label}
    </Button>
  );
}

export function SourceGapPanel({
  metadataId,
  entries,
}: {
  metadataId: number;
  entries?: CompletenessEntry[];
}) {
  const { t } = useTranslation("metadata");
  const { data } = useSourceGaps(metadataId, entries);
  const note = useGapNote();

  if (!data || data.items.length === 0) return null;
  return (
    <Card withBorder radius="md" p="md" id="source-gaps">
      <Group justify="space-between" mb="xs">
        <Title order={5}>{t("sourceGaps.title")}</Title>
        <RetryButton metadataId={metadataId} items={null} label={t("sourceGaps.retryAll")} />
      </Group>
      <Text size="xs" c="dimmed" mb="sm">
        {t("sourceGaps.hint")}
      </Text>
      <Stack gap="md">
        {data.items.map((gap) => (
          <Stack key={gap.item} gap={4}>
            <Group gap="xs">
              <Text size="sm" fw={600}>
                {t(`completeness.items.${gap.item}`)}
              </Text>
              <Badge
                size="sm"
                variant="light"
                color={gap.state === "failed" ? "yellow" : "gray"}
                style={{ textTransform: "none" }}
              >
                {t(`sourceGaps.state.${gap.state as "nosource" | "partial" | "failed"}`)}
              </Badge>
              <RetryButton
                metadataId={metadataId}
                items={[gap.item]}
                label={t("sourceGaps.retry")}
                ariaLabel={`${t("sourceGaps.retry")} ${t(`completeness.items.${gap.item}`)}`}
              />
            </Group>
            <Text size="xs">{note(gap)}</Text>
            {gap.max_auto_retries === 0 ? null : (
              <Text size="xs" c="dimmed">
                {t("sourceGaps.retries", {
                  count: gap.auto_retries,
                  max: gap.max_auto_retries,
                  last: when(gap.last_retry_at),
                })}
              </Text>
            )}
            {gap.sites.length > 0 ? <SiteTable sites={gap.sites} /> : null}
            {gap.urls.map((url) => (
              <Text key={url.url} size="xs" style={{ wordBreak: "break-all" }}>
                <Anchor href={url.url} target="_blank" rel="noreferrer" size="xs">
                  {url.url}
                </Anchor>
                {" · "}
                {[
                  url.site,
                  t(`sourceGaps.url.${url.outcome}` as never, { defaultValue: url.outcome }),
                  url.http_status ? `HTTP ${url.http_status}` : null,
                  url.at ? when(url.at) : null,
                  url.history_missing
                    ? t("sourceGaps.historyMissing")
                    : (url.count ?? 0) > 1
                      ? t("sourceGaps.times", { count: url.count })
                      : null,
                  url.exit ? t("sourceGaps.exit", { exit: url.exit }) : t("sourceGaps.noExit"),
                  url.same_exit_ok ? t("sourceGaps.sameExitOk") : null,
                  url.next_at ? t("sourceGaps.note.next", { time: when(url.next_at) }) : null,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </Text>
            ))}
            {gap.resources.length > 0 ? (
              <Text size="xs" c="dimmed">
                {gap.resources
                  .map(
                    (r) =>
                      `${t(`sourceGaps.resourceName.${r.name}` as never, { defaultValue: r.name })}: ${t(`sourceGaps.resourceStatus.${r.status}` as never, { defaultValue: r.status })}`, // 键由后端代号拼成, 缺文案时原样显示
                  )
                  .join(" · ")}
              </Text>
            ) : null}
          </Stack>
        ))}
      </Stack>
    </Card>
  );
}

function SiteTable({ sites }: { sites: SourceGapSite[] }) {
  const { t } = useTranslation("metadata");
  const sort = useLocalSort("sourceGaps.sites", SITE_SORT_KEYS);
  const outcome = useMemo(
    () => (row: SourceGapSite) =>
      t(`sourceGaps.outcome.${row.outcome}` as never, { defaultValue: row.outcome }) as string,
    [t],
  );
  const accessors = useMemo<SortAccessors<SourceGapSite, SiteSortKey>>(
    () => ({ site: (row) => row.site, outcome, at: (row) => row.at ?? null }),
    [outcome],
  );
  const rows = useSortedRows(sites, accessors, sort.sortBy, sort.order);
  return (
    <Table verticalSpacing={2} fz="xs">
      <Table.Thead>
        <Table.Tr>
          <SortableTh field="site" label={t("sourceGaps.columns.site")} {...sort} />
          <SortableTh field="outcome" label={t("sourceGaps.columns.outcome")} {...sort} />
          <SortableTh field="at" label={t("sourceGaps.columns.at")} {...sort} />
          <Table.Th>{t("sourceGaps.columns.how")}</Table.Th>
        </Table.Tr>
      </Table.Thead>
      <Table.Tbody>
        {rows.map((row) => (
          <Table.Tr key={row.site}>
            <Table.Td>
              {row.site}
              <Text span size="xs" c="dimmed">
                {" "}
                {t(`sourceGaps.role.${row.role}` as never, { defaultValue: row.role })}
              </Text>
            </Table.Td>
            <Table.Td>
              {[
                outcome(row),
                row.http_status ? `HTTP ${row.http_status}` : null,
                row.reason
                  ? t(`tasks:reason.${row.reason}` as never, { defaultValue: row.reason })
                  : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Table.Td>
            <Table.Td>
              {when(row.at)}
              {(row.count ?? 0) > 1 ? ` · ${t("sourceGaps.times", { count: row.count })}` : ""}
            </Table.Td>
            <Table.Td>
              {[
                row.how ? t(`sourceGaps.how.${row.how}` as never, { defaultValue: row.how }) : null,
                row.how === "direct"
                  ? row.exit
                    ? t("sourceGaps.exit", { exit: row.exit })
                    : t("sourceGaps.noExit")
                  : null,
              ]
                .filter(Boolean)
                .join(" · ") || "-"}
            </Table.Td>
          </Table.Tr>
        ))}
      </Table.Tbody>
    </Table>
  );
}
