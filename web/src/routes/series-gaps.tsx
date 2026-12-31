import {
  Alert,
  Anchor,
  Button,
  Center,
  Group,
  Loader,
  Stack,
  Table,
  Tabs,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCheck, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  markSeriesWorksSeenMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesCatalogItem, SeriesCatalogSeries } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { ListPagination } from "@/components/common/list-pagination";
import { SeriesFilterBar } from "@/components/series/series-filter-bar";
import {
  SERIES_PAGE_SIZE,
  useSeriesCatalogList,
} from "@/components/series/use-series-catalog-list";
import { tabView } from "@/lib/last-view";
import { useFromHere } from "@/lib/origin";
import { LibraryTabs } from "@/components/library-shelf/library-tabs"; // (fork)
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { SortableTh } from "@/components/common/sortable-th";
import { useUrlPage, useUrlSort } from "@/lib/url-state";
import { seriesFilterSearchShape, useSeriesListFilter } from "@/lib/series-list-filter";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { SeriesAlertsTab } from "@/components/series/series-alerts-tab";
import { SeriesCounts } from "@/components/series/series-counts";
import { invalidateSeriesQueries } from "@/components/series/series-queries";
import { SeriesSubscriptionsTab } from "@/components/series/series-subscriptions-tab";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { EnumToggle } from "@/components/common/enum-toggle"; // (fork)
import { SeriesPosterGrid } from "@/components/series/series-poster-grid"; // (fork)
import { SERIES_OVERVIEW_VIEWS, useUIStore } from "@/stores/ui"; // (fork)

const seriesGapsSearchSchema = z.object({
  tab: z.enum(["overview", "subscriptions", "new"]).optional(),
  /** (fork) 「订阅」标签页的页码 (第 1 页不写进地址). */
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** (fork) 表头排序 (字段与方向); 默认顺序不写进地址. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
  /** (fork) 「总览」「订阅」共用的筛选条件 (搜索 / 种类 / 缺口 / 订阅 / 新片 / 刷新出错), 见 `useSeriesListFilter`. */
  ...seriesFilterSearchShape,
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
  const here = useFromHere();
  return (
    <Link
      to="/series-gaps/$facetId"
      params={{ facetId: String(series.id) }}
      search={{ tab, ...here }}
      style={{ textDecoration: "none" }}
    >
      <Anchor component="span" size="sm">
        {series.name}
      </Anchor>
    </Link>
  );
}

const OVERVIEW_SORT_FIELDS = ["series", "error", "refreshed"] as const;

function SeriesGapsPage() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const { tab = "overview" } = Route.useSearch();
  const navigate = Route.useNavigate();
  return (
    <Stack gap="md">
      {/* 是片库的一个页签 (地址不变), 标题与片库一致. */}
      <PageHeader title={t("common:nav.meta")} description={t("description")} />
      <LibraryTabs active="gaps" />
      <Tabs
        value={tab}
        onChange={(value) => {
          const next = value === "subscriptions" || value === "new" ? value : undefined;
          // 各页签的筛选与排序各记各的, 换过去时带上那边上次的.
          void navigate({
            search: { ...tabView("/series-gaps", next ?? "overview"), tab: next },
          });
        }}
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
  const filter = useSeriesListFilter();
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(OVERVIEW_SORT_FIELDS);
  const here = useFromHere();
  const query = useSeriesCatalogList(filter, page, sortBy, order);
  const { data, isLoading } = query;
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / SERIES_PAGE_SIZE));
  const unresolved = data?.unresolved ?? [];
  // (fork) 海报 / 列表切换, 记在浏览器本地.
  const view = useUIStore((s) => s.seriesOverviewView);
  const setView = useUIStore((s) => s.setSeriesOverviewView);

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
        search={{ tab: "overview", ...here }}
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
        <EnumToggle
          options={SERIES_OVERVIEW_VIEWS}
          value={view}
          onChange={setView}
          getLabel={(v) => t(`view.${v}`)}
          ariaLabel={t("view.label")}
        />
        <Button
          size="sm"
          leftSection={<IconRefresh size={16} />}
          loading={refreshAll.isPending}
          onClick={() => refreshAll.mutate({ body: { type: "series_refresh" } })}
        >
          {t("refreshAll")}
        </Button>
      </Group>

      <SeriesFilterBar filter={filter} kindCounts={data?.kind_counts} />

      {isLoading && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {/* (fork) 读取失败不当成「还没有清单」 */}
      {query.isError && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {!isLoading && !query.isError && items.length === 0 && (
        <EmptyState
          variant={(data?.all_total ?? 0) > 0 ? "filtered" : "empty"}
          message={(data?.all_total ?? 0) > 0 ? undefined : t("empty")}
          onClearFilters={filter.clear}
        />
      )}
      {items.length > 0 && view === "grid" && <SeriesPosterGrid items={items} tab="overview" />}
      {items.length > 0 && view === "list" && (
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
      <ListPagination
        totalPages={totalPages}
        page={Math.min(page, totalPages)}
        onChange={setPage}
      />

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
