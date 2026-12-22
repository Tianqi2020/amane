import { Anchor, Badge, Button, Group, Paper, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getPlaceholderReviewOptions,
  getPlaceholderReviewQueryKey,
  setPlaceholderVerdictMutation,
} from "@/client/@tanstack/react-query.gen";
import { SortableTh } from "@/components/common/sortable-th";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import type { SuspectedPlaceholder } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

const SORT_FIELDS = ["url", "kind", "size", "reason"] as const;
type SortField = (typeof SORT_FIELDS)[number];
const SORT_ACCESSORS: SortAccessors<SuspectedPlaceholder, SortField> = {
  url: (s) => s.url,
  kind: (s) => s.kind,
  size: (s) => s.size,
  reason: (s) => s.reason,
};

/** 疑似占位图待审: 下载到的图小于所属类别的下限 (或重下时远小于旧文件) 时没有被采用, 在这里确认是占位图还是正常图. */
export function PlaceholderReviewCard() {
  const { t } = useTranslation("dataUsage");
  const { data, error } = useQuery(getPlaceholderReviewOptions());
  const verdict = useAppMutation({
    mutationOptions: setPlaceholderVerdictMutation(),
    invalidates: [getPlaceholderReviewQueryKey()],
  });

  const { sortBy, order, onSort } = useLocalSort("placeholders", SORT_FIELDS);
  const rawSuspects = data?.suspects ?? [];
  const suspects = useSortedRows(rawSuspects, SORT_ACCESSORS, sortBy, order);
  // 只让被点的那一行转圈 (按哈希认: 同哈希的几行一起裁决, 一起转).
  const pendingHash = verdict.isPending ? verdict.variables?.body.sha256 : undefined;

  return (
    <Paper withBorder p="md" data-testid="placeholder-review">
      <Stack gap="xs">
        <Group justify="space-between">
          <Title order={4}>{t("placeholders.title")}</Title>
          <Badge
            variant="light"
            color={suspects.length > 0 ? toneColor("warning") : toneColor("neutral")}
          >
            {suspects.length}
          </Badge>
        </Group>
        <Text size="sm" c="dimmed">
          {t("placeholders.hint")}
        </Text>
        {error ? (
          <Text c={toneColor("danger")} size="sm">
            {extractErrorMessage(error, t("placeholders.loadError"))}
          </Text>
        ) : null}
        {suspects.length === 0 ? (
          <Text size="sm" c="dimmed">
            {t("placeholders.empty")}
          </Text>
        ) : (
          <Table withRowBorders verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <SortableTh
                  field="url"
                  label={t("placeholders.url")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="kind"
                  label={t("placeholders.kind")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="size"
                  label={t("placeholders.size")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="reason"
                  label={t("placeholders.reason")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {suspects.map((s) => (
                <Table.Tr key={s.url}>
                  <Table.Td style={{ wordBreak: "break-all" }}>
                    {/^https?:\/\//i.test(s.url) ? (
                      <Anchor href={s.url} target="_blank" rel="noreferrer noopener" size="sm">
                        {s.url}
                      </Anchor>
                    ) : (
                      s.url
                    )}
                  </Table.Td>
                  <Table.Td>
                    {s.kind ? t(`placeholders.kinds.${s.kind}`, { defaultValue: s.kind }) : "-"}
                  </Table.Td>
                  <Table.Td>
                    {formatFileSize(s.size)}
                    {s.old_size != null ? ` / ${formatFileSize(s.old_size)}` : ""}
                  </Table.Td>
                  <Table.Td>
                    {t(`placeholders.reasons.${s.reason}`, { defaultValue: s.reason })}
                  </Table.Td>
                  <Table.Td>
                    <Group gap="xs" wrap="nowrap">
                      <Button
                        size="compact-xs"
                        color={toneColor("danger")}
                        variant="light"
                        loading={pendingHash === s.sha256}
                        onClick={() =>
                          verdict.mutate({ body: { sha256: s.sha256, verdict: "placeholder" } })
                        }
                      >
                        {t("placeholders.confirmPlaceholder")}
                      </Button>
                      <Button
                        size="compact-xs"
                        variant="light"
                        loading={pendingHash === s.sha256}
                        onClick={() =>
                          verdict.mutate({ body: { sha256: s.sha256, verdict: "normal" } })
                        }
                      >
                        {t("placeholders.confirmNormal")}
                      </Button>
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        )}
      </Stack>
    </Paper>
  );
}
