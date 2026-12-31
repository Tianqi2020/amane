import { Badge, Card, Collapse, Group, Stack, Table, Text, Title, Tooltip } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { TFunction } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listOutputsOptions } from "@/client/@tanstack/react-query.gen";
import type { OutputItem } from "@/client/types.gen";
import { toneColor } from "@/lib/ui-colors";
import { QueryError } from "@/components/common/query-error";
import { SortableTh } from "@/components/common/sortable-th";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { formatFileSize } from "@/lib/utils";

const STATUS_COLOR: Record<string, string> = {
  ok: "teal",
  missing: "red",
  modified: toneColor("warning"),
  replaced: "red",
  unreadable: toneColor("warning"),
};

const SORT_FIELDS = ["path", "kind", "action", "size", "at", "task", "check"] as const;
type SortField = (typeof SORT_FIELDS)[number];
const SORT_ACCESSORS: SortAccessors<OutputItem, SortField> = {
  path: (i) => i.path,
  kind: (i) => i.kind,
  action: (i) => i.action,
  size: (i) => i.size,
  at: (i) => new Date(i.at).getTime(),
  task: (i) => i.task_id,
  check: (i) => i.check_status,
};

/** NFO 行的「需要重写」标记文字: 值变了列出变了的字段, 设置变了写明设置. */
function staleLabel(t: TFunction<"dataUsage">, item: OutputItem): string {
  if (item.stale_status === "stale_settings") return t("outputs.stale.needsRewriteSettings");
  let fields: string[] = [];
  try {
    fields = JSON.parse(item.stale_fields ?? "[]") as string[];
  } catch {
    fields = [];
  }
  const list = fields.map((f) => t(`outputs.stale.fields.${f}`, { defaultValue: f })).join("、");
  return t("outputs.stale.needsRewrite", { fields: list });
}

/** 影片详情「已写到 NAS」: 这部片现在应在 NAS 上的文件 (清单里应有东西的当前行, 不含删除 / 挪走 / 撤回), 写它的任务号与最近一次核对的状态. 折叠, 展开才列表. */
export function OutputsPanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation(["dataUsage", "common"]);
  const [open, setOpen] = useState(false);
  const query = useQuery({
    ...listOutputsOptions({
      query: { metadata_id: metadataId, present_only: true, limit: 200 },
    }),
    retry: false,
  });
  const { data } = query;
  const { sortBy, order, onSort } = useLocalSort("outputs", SORT_FIELDS);
  const rawItems = data?.items ?? [];
  const items = useSortedRows(rawItems, SORT_ACCESSORS, sortBy, order);
  if (query.isError && data === undefined) {
    return (
      <QueryError
        error={query.error}
        title={`${t("outputs.detailTitle")}: ${t("common:status.error")}`}
        onRetry={() => void query.refetch()}
      />
    );
  }
  if (items.length === 0) return null;
  const problems = items.filter((i) => i.check_status != null && i.check_status !== "ok").length;

  return (
    <Card withBorder padding="md" data-testid="outputs-panel">
      <Group
        justify="space-between"
        onClick={() => setOpen((v) => !v)}
        style={{ cursor: "pointer" }}
      >
        <Title order={4}>{t("outputs.detailTitle")}</Title>
        <Group gap="xs">
          <Badge variant="light" color="gray">
            {t("outputs.current", { value: data?.total ?? items.length })}
          </Badge>
          {problems > 0 ? (
            <Badge variant="light" color="red">
              {t("outputs.problems", { value: problems })}
            </Badge>
          ) : null}
        </Group>
      </Group>
      <Collapse expanded={open}>
        <Stack gap="xs" mt="sm">
          <Table withRowBorders={false} fz="xs">
            <Table.Thead>
              <Table.Tr>
                <SortableTh
                  field="path"
                  label={t("outputs.columns.path")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="kind"
                  label={t("outputs.columns.kind")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="action"
                  label={t("outputs.columns.action")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="size"
                  label={t("outputs.columns.size")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="at"
                  label={t("outputs.columns.at")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="task"
                  label={t("outputs.columns.task")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="check"
                  label={t("outputs.columns.check")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td style={{ wordBreak: "break-all" }}>{item.path}</Table.Td>
                  <Table.Td>
                    {t(`outputs.kinds.${item.kind}`, {
                      defaultValue: item.kind,
                    })}
                  </Table.Td>
                  <Table.Td>
                    {t(`outputs.actions.${item.action}`, {
                      defaultValue: item.action,
                    })}
                    {item.test_mode ? ` (${t("outputs.testMode")})` : ""}
                  </Table.Td>
                  <Table.Td>{item.size != null ? formatFileSize(item.size) : "—"}</Table.Td>
                  <Table.Td>{new Date(item.at).toLocaleString()}</Table.Td>
                  <Table.Td>{item.task_id != null ? `#${item.task_id}` : "—"}</Table.Td>
                  <Table.Td>
                    {item.check_status ? (
                      <Tooltip label={item.check_detail} disabled={!item.check_detail}>
                        <Badge variant="light" color={STATUS_COLOR[item.check_status] ?? "gray"}>
                          {t(`outputs.status.${item.check_status}`, {
                            defaultValue: item.check_status,
                          })}
                        </Badge>
                      </Tooltip>
                    ) : (
                      <Text size="xs" c="dimmed">
                        {t("outputs.status.unchecked")}
                      </Text>
                    )}
                    {item.stale_status === "stale_values" ||
                    item.stale_status === "stale_settings" ? (
                      <Badge
                        variant="light"
                        color={toneColor("warning")}
                        ml={4}
                        data-testid="nfo-needs-rewrite"
                      >
                        {staleLabel(t, item)}
                      </Badge>
                    ) : null}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Stack>
      </Collapse>
    </Card>
  );
}
