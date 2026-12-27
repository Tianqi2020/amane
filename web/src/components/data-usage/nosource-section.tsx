// (fork) 「补抓缺的资料」卡里的「暂时找不到」一节: 按资料项的部数、等着再试的部数, 全部再试 (先给请求估计) 与重新盘点.
import { Button, Group, Stack, Table, Text, Title } from "@mantine/core";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getBackfillStatusQueryKey,
  rescanSourceGapsMutation,
  retryAllSourceGapsMutation,
} from "@/client/@tanstack/react-query.gen";
import type { NosourceItemCount, NosourceSummary } from "@/client/types.gen";
import { SortableTh } from "@/components/common/sortable-th";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";

const SORT_KEYS = ["item", "nosource", "partial"] as const;
type SortKey = (typeof SORT_KEYS)[number];

export function NosourceSection({ summary }: { summary: NosourceSummary }) {
  const { t } = useTranslation(["dataUsage", "metadata"]);
  const sort = useLocalSort("dataUsage.nosource", SORT_KEYS);
  const [estimating, setEstimating] = useState(false);
  const invalidates = [getBackfillStatusQueryKey()];
  const retry = useAppMutation({ mutationOptions: retryAllSourceGapsMutation(), invalidates });
  const rescan = useAppMutation({ mutationOptions: rescanSourceGapsMutation(), invalidates });
  const accessors = useMemo<SortAccessors<NosourceItemCount, SortKey>>(
    () => ({
      item: (row) => t(`metadata:completeness.items.${row.item}`),
      nosource: (row) => row.nosource,
      partial: (row) => row.partial,
    }),
    [t],
  );
  const rows = useSortedRows(summary.items, accessors, sort.sortBy, sort.order);

  async function onRetry() {
    setEstimating(true);
    try {
      const estimate = await retry.mutateAsync({ body: { dry_run: true } });
      const requests = Object.entries(estimate.requests)
        .map(([site, count]) => `${site} ${count}`)
        .join(", ");
      const ok = await confirm({
        title: t("nosource.retry"),
        message: estimate.films
          ? t("nosource.confirm", { films: estimate.films, requests: requests || "0" })
          : t("nosource.none"),
        confirmLabel: t("nosource.retry"),
        danger: false,
      });
      if (ok && estimate.films) retry.mutate({ body: { dry_run: false } });
    } catch {
      // 出错提示由 useAppMutation 给
    } finally {
      setEstimating(false);
    }
  }

  return (
    <Stack gap={4}>
      <Title order={5}>{t("nosource.title")}</Title>
      <Text size="sm" c="dimmed">
        {t("nosource.hint")}
      </Text>
      {rows.length > 0 ? (
        <Table verticalSpacing={4}>
          <Table.Thead>
            <Table.Tr>
              <SortableTh field="item" label={t("nosource.columns.item")} {...sort} />
              <SortableTh
                field="nosource"
                label={t("nosource.columns.nosource")}
                ta="right"
                {...sort}
              />
              <SortableTh
                field="partial"
                label={t("nosource.columns.partial")}
                ta="right"
                {...sort}
              />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {rows.map((row) => (
              <Table.Tr key={row.item}>
                <Table.Td>{t(`metadata:completeness.items.${row.item}`)}</Table.Td>
                <Table.Td ta="right">{row.nosource}</Table.Td>
                <Table.Td ta="right">{row.partial}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      ) : (
        <Text size="sm">{t("nosource.empty")}</Text>
      )}
      {Object.entries(summary.waiting).map(([cause, count]) => (
        <Text key={cause} size="xs" c="dimmed">
          {t(`nosource.waiting.${cause}` as never, { count, defaultValue: `${cause}: ${count}` })}
        </Text>
      ))}
      <Group gap="xs">
        <Button
          size="xs"
          variant="default"
          loading={estimating || retry.isPending}
          onClick={() => void onRetry()}
        >
          {t("nosource.retry")}
        </Button>
        <Button
          size="xs"
          variant="default"
          loading={rescan.isPending}
          onClick={() => rescan.mutate({})}
        >
          {t("nosource.rescan")}
        </Button>
      </Group>
    </Stack>
  );
}
