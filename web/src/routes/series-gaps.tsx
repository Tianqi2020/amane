import {
  Alert,
  Anchor,
  Button,
  Center,
  Group,
  Loader,
  Stack,
  Switch,
  Table,
  Tabs,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCheck, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  listSeriesCatalogsOptions,
  markSeriesWorksSeenMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesCatalogItem, SeriesCatalogSeries } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { SortableTh } from "@/components/common/sortable-th";
import { useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { useUrlSort } from "@/lib/url-state";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { SeriesAlertsTab } from "@/components/series/series-alerts-tab";
import { SeriesCounts } from "@/components/series/series-counts";
import { invalidateSeriesQueries } from "@/components/series/series-queries";
import { SeriesSubscriptionsTab } from "@/components/series/series-subscriptions-tab";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";

const seriesGapsSearchSchema = z.object({
  tab: z.enum(["overview", "subscriptions", "new"]).optional(),
  /** (fork) 「订阅」标签页的页码 (第 1 页不写进地址). */
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** (fork) 表头排序 (字段与方向); 默认顺序不写进地址. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
});

export const Route = createFileRoute("/series-gaps")({
  validateSearch: seriesGapsSearchSchema,
  component: SeriesGapsPage,
});

function SeriesLink({
  series,
  tab,
}: {
  series: SeriesCatalogSeries;
  tab: "overview" | "subscriptions" | "new";
}) {
  return (
    <Link
      to="/series-gaps/$facetId"
      params={{ facetId: String(series.id) }}
      search={{ tab }}
      style={{ textDecoration: "none" }}
    >
      <Anchor component="span" size="sm">
        {series.name}
      </Anchor>
    </Link>
  );
}

const KIND_ORDER = ["reissue", "split", "compilation", "edition"] as const;

const OVERVIEW_SORT_FIELDS = ["series", "error", "refreshed"] as const;
type OverviewSortField = (typeof OVERVIEW_SORT_FIELDS)[number];
const OVERVIEW_ACCESSORS: SortAccessors<SeriesCatalogItem, OverviewSortField> = {
  series: (item) => item.series[0]?.name ?? item.name,
  error: (item) => item.error,
  refreshed: (item) => item.refreshed_at,
};

function SeriesGapsPage() {
  const { t } = useTranslation("seriesGaps");
  const { tab = "overview" } = Route.useSearch();
  const navigate = Route.useNavigate();
  return (
    <Stack gap="md">
      <PageHeader title={t("title")} description={t("description")} />
      <Tabs
        value={tab}
        onChange={(value) =>
          void navigate({
            search: { tab: value === "subscriptions" || value === "new" ? value : undefined },
          })
        }
      >
        <ScrollTabsList>
          <Tabs.Tab value="overview">{t("tabs.overview")}</Tabs.Tab>
          <Tabs.Tab value="subscriptions">{t("tabs.subscriptions")}</Tabs.Tab>
          <Tabs.Tab value="new">{t("tabs.new")}</Tabs.Tab>
        </ScrollTabsList>
        <Tabs.Panel value="overview" pt="md">
          <OverviewTab />
        </Tabs.Panel>
        <Tabs.Panel value="subscriptions" pt="md">
          <SeriesSubscriptionsTab />
        </Tabs.Panel>
        <Tabs.Panel value="new" pt="md">
          <SeriesAlertsTab />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}

function OverviewTab() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery(listSeriesCatalogsOptions());
  const { sortBy, order, onSort } = useUrlSort(OVERVIEW_SORT_FIELDS);
  const [showHiddenOnly, setShowHiddenOnly] = useState(false);
  const allItems = data?.items ?? [];
  // 清单里只有分割版 / 合集 / 重发 / 版本时没有正片可补, 默认不列 (开关显示, 与系列页「显示非正片」一致).
  const hiddenOnly = allItems.filter((item) => item.counts.total === 0 && item.counts.limited > 0);
  // 开关旁写清楚藏了什么: 按种类数有多少个清单带这种非正片.
  const hiddenKinds = KIND_ORDER.map((kind) => ({
    kind,
    count: hiddenOnly.filter((item) => (item.counts.limited_kinds?.[kind] ?? 0) > 0).length,
  })).filter((entry) => entry.count > 0);
  const hiddenKindsText = hiddenKinds
    .map((entry) => `${t(`kind.${entry.kind}`)} ${entry.count}`)
    .join(", ");
  const rawItems = showHiddenOnly
    ? allItems
    : allItems.filter((item) => !(item.counts.total === 0 && item.counts.limited > 0));
  const items = useSortedRows(rawItems, OVERVIEW_ACCESSORS, sortBy, order);
  const unresolved = data?.unresolved ?? [];

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const refreshAll = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ message: t("refreshQueued"), color: notificationColor("submitted") }),
    onError,
  });
  const markSeen = useMutation({
    ...markSeriesWorksSeenMutation(),
    onSuccess: () => {
      invalidateSeriesQueries(queryClient);
      notifications.show({ message: t("markSeenDone"), color: notificationColor("success") });
    },
    onError,
  });

  function seriesCells(item: SeriesCatalogItem) {
    return item.series.length > 0 ? (
      <Stack gap={2}>
        {item.series.map((series) => (
          <SeriesLink key={series.id} series={series} tab="overview" />
        ))}
      </Stack>
    ) : (
      // 没有本地系列关联的清单: 按清单 id 进详情页.
      <Link
        to="/series-gaps/catalog/$catalogId"
        params={{ catalogId: String(item.id) }}
        search={{ tab: "overview" }}
        style={{ textDecoration: "none" }}
      >
        <Anchor component="span" size="sm">
          {item.name}
        </Anchor>
      </Link>
    );
  }

  return (
    <Stack gap="md">
      <Group justify="flex-end">
        <Button
          size="sm"
          leftSection={<IconRefresh size={16} />}
          loading={refreshAll.isPending}
          onClick={() => refreshAll.mutate({ body: { type: "series_refresh" } })}
        >
          {t("refreshAll")}
        </Button>
      </Group>

      {hiddenOnly.length > 0 && (
        <Switch
          size="xs"
          checked={showHiddenOnly}
          onChange={(event) => setShowHiddenOnly(event.currentTarget.checked)}
          label={t("overview.showHiddenOnly", {
            count: hiddenOnly.length,
            kinds: hiddenKindsText,
          })}
        />
      )}

      {isLoading && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {!isLoading && items.length === 0 && <EmptyState message={t("empty")} />}
      {items.length > 0 && (
        <Table.ScrollContainer minWidth={640} type="native">
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <SortableTh
                  field="series"
                  label={t("colSeries")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="error"
                  label={t("colError")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="refreshed"
                  label={t("colRefreshed")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <Table.Th style={{ whiteSpace: "nowrap" }}>{t("colActions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>{seriesCells(item)}</Table.Td>
                  <Table.Td>
                    <Stack gap={4}>
                      <SeriesCounts counts={item.counts} />
                      {item.error && (
                        <Text size="xs" c="red">
                          {t("section.refreshError", { reason: item.error })}
                        </Text>
                      )}
                    </Stack>
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" c="dimmed">
                      {item.refreshed_at
                        ? new Date(item.refreshed_at).toLocaleString()
                        : t("neverRefreshed")}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    {item.counts.new > 0 && (
                      <Button
                        size="compact-xs"
                        variant="light"
                        color={toneColor("warning")}
                        leftSection={<IconCheck size={12} />}
                        loading={markSeen.isPending}
                        onClick={() => markSeen.mutate({ body: { catalog_ids: [item.id] } })}
                      >
                        {t("markSeen")}
                      </Button>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}

      {unresolved.length > 0 && (
        <Stack gap="xs">
          <Title order={3}>{t("unresolvedTitle")}</Title>
          <Alert variant="light" color={toneColor("neutral")}>
            {t("unresolvedHint")}
          </Alert>
          <Table verticalSpacing="xs">
            <Table.Tbody>
              {unresolved.map((item) => (
                <Table.Tr key={item.series.id}>
                  <Table.Td>
                    <SeriesLink series={item.series} tab="overview" />
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" c="dimmed">
                      {item.error}
                    </Text>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Stack>
      )}
    </Stack>
  );
}
