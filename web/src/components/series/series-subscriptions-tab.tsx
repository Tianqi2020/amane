import {
  Anchor,
  Badge,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Paper,
  Stack,
  Table,
  Text,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconBellMinus, IconBellPlus, IconClockPlay, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useState, type ReactNode } from "react";
import { QueryError } from "@/components/common/query-error";
import { SortableTh } from "@/components/common/sortable-th";
import { useFromHere } from "@/lib/origin";
import { useSeriesListFilter } from "@/lib/series-list-filter";
import { useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listSchedulesOptions,
  setSeriesCatalogsSubscriptionMutation,
  submitTaskMutation,
  triggerScheduleMutation,
} from "@/client/@tanstack/react-query.gen";
import { CountBadge } from "@/components/common/count-badge";
import { EmptyState } from "@/components/common/empty-state";
import { ListPagination } from "@/components/common/list-pagination";
import { CronSummary } from "@/components/cron-picker";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { invalidateSeriesQueries } from "./series-queries";
import { SeriesFilterBar } from "./series-filter-bar";
import { SERIES_PAGE_SIZE, useSeriesCatalogList } from "./use-series-catalog-list";

/** 订阅页签顶部: 订阅刷新的定时任务 (周期在「定时任务」页调整); 没有时给一个立即刷新按钮. */
/** (fork) 定时任务并入任务页的分页 (`/tasks?tab=schedules`). Anchor 的多态属性不带路由类型, 用 href + 站内导航. */
function SchedulesAnchor({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
  return (
    <Anchor
      href="/tasks?tab=schedules"
      size="sm"
      onClick={(event) => {
        event.preventDefault();
        void navigate({ to: "/tasks", search: { tab: "schedules" } });
      }}
    >
      {children}
    </Anchor>
  );
}

function RefreshScheduleRow() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const { data } = useQuery(listSchedulesOptions());
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const trigger = useMutation({
    ...triggerScheduleMutation(),
    onSuccess: () =>
      notifications.show({ message: t("refreshQueued"), color: notificationColor("submitted") }),
    onError,
  });
  const refreshNow = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ message: t("refreshQueued"), color: notificationColor("submitted") }),
    onError,
  });
  const schedules = (data?.items ?? []).filter(
    (schedule) =>
      schedule.task_type === "series_refresh" &&
      schedule.payload.type === "series_refresh" &&
      schedule.payload.subscribed_only === true,
  );

  return (
    <Paper withBorder radius="md" p="sm">
      <Stack gap="xs">
        {schedules.length === 0 && (
          <Group justify="space-between" wrap="wrap">
            <Text size="sm" c="dimmed">
              {t("subscriptions.noSchedule")}
            </Text>
            <Group gap="xs">
              <Button
                size="xs"
                variant="light"
                leftSection={<IconRefresh size={14} />}
                loading={refreshNow.isPending}
                onClick={() =>
                  refreshNow.mutate({ body: { type: "series_refresh", subscribed_only: true } })
                }
              >
                {t("subscriptions.refreshNow")}
              </Button>
              <SchedulesAnchor>{t("subscriptions.adjustSchedule")}</SchedulesAnchor>
            </Group>
          </Group>
        )}
        {schedules.map((schedule) => (
          <Group key={schedule.id} justify="space-between" wrap="wrap">
            <Group gap="xs">
              <Badge
                variant="light"
                color={schedule.enabled ? toneColor("success") : toneColor("neutral")}
              >
                {schedule.enabled ? t("subscriptions.enabled") : t("subscriptions.disabled")}
              </Badge>
              <CronSummary expression={schedule.cron} />
              <Text size="xs" c="dimmed">
                {t("subscriptions.nextRun", {
                  time: schedule.next_run
                    ? new Date(schedule.next_run).toLocaleString()
                    : t("subscriptions.never"),
                })}
              </Text>
            </Group>
            <Group gap="xs">
              <Button
                size="xs"
                variant="light"
                leftSection={<IconClockPlay size={14} />}
                loading={trigger.isPending}
                onClick={() => trigger.mutate({ path: { schedule_id: schedule.id } })}
              >
                {t("subscriptions.runNow")}
              </Button>
              <SchedulesAnchor>{t("subscriptions.adjustSchedule")}</SchedulesAnchor>
            </Group>
          </Group>
        ))}
      </Stack>
    </Paper>
  );
}

const SORT_FIELDS = ["series", "subscribed", "refreshed", "new"] as const;

/** 「订阅」页签: 全部清单, 批量加入 / 移出订阅. */
export function SeriesSubscriptionsTab() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const filter = useSeriesListFilter();
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);
  const here = useFromHere();
  const query = useSeriesCatalogList(filter, page, sortBy, order);
  const { data, isLoading } = query;

  // 筛选与分页都在接口层: items 只是当前页, filtered_ids 是满足条件的全部清单 id (跨页选择用).
  const pageItems = data?.items ?? [];
  const filteredIds = data?.filtered_ids ?? [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / SERIES_PAGE_SIZE));
  const currentPage = Math.min(page, totalPages);
  const selectedFiltered = filteredIds.filter((id) => selected.has(id));
  const selectedOnPage = pageItems.filter((item) => selected.has(item.id));
  const allChecked = pageItems.length > 0 && selectedOnPage.length === pageItems.length;

  const setSubscribed = useMutation({
    ...setSeriesCatalogsSubscriptionMutation(),
    onSuccess: (_res, vars) => {
      invalidateSeriesQueries(queryClient);
      setSelected(new Set());
      notifications.show({
        message: vars.body.subscribed
          ? t("subscriptions.subscribedDone")
          : t("subscriptions.unsubscribedDone"),
        color: notificationColor("success"),
      });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });

  function toggle(id: number, checked: boolean) {
    const next = new Set(selected);
    if (checked) next.add(id);
    else next.delete(id);
    setSelected(next);
  }

  function apply(subscribed: boolean) {
    setSubscribed.mutate({
      body: { catalog_ids: selectedFiltered, subscribed },
    });
  }

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("subscriptions.description")}
      </Text>
      <RefreshScheduleRow />
      <SeriesFilterBar filter={filter} kindCounts={data?.kind_counts} />
      <Group gap="sm" wrap="wrap">
        <Group gap="xs" ml="auto" wrap="wrap">
          <Button
            size="sm"
            variant="light"
            leftSection={<IconBellPlus size={14} />}
            disabled={selectedFiltered.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(true)}
          >
            {t("subscriptions.subscribe", { num: selectedFiltered.length })}
          </Button>
          <Button
            size="sm"
            variant="light"
            color="gray"
            leftSection={<IconBellMinus size={14} />}
            disabled={selectedFiltered.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(false)}
          >
            {t("subscriptions.unsubscribe", { num: selectedFiltered.length })}
          </Button>
        </Group>
      </Group>

      {isLoading && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {query.isError && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {!isLoading && !query.isError && total === 0 && (
        <EmptyState
          variant={(data?.all_total ?? 0) > 0 ? "filtered" : "empty"}
          message={(data?.all_total ?? 0) > 0 ? undefined : t("subscriptions.empty")}
          onClearFilters={filter.clear}
        />
      )}
      {total > 0 && (
        <Table.ScrollContainer minWidth={720} type="native">
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox
                    checked={allChecked}
                    indeterminate={selectedOnPage.length > 0 && !allChecked}
                    onChange={(event) => {
                      const next = new Set(selected);
                      for (const item of pageItems) {
                        if (event.currentTarget.checked) next.add(item.id);
                        else next.delete(item.id);
                      }
                      setSelected(next);
                    }}
                    aria-label={t("subscriptions.selectAll")}
                  />
                </Table.Th>
                <SortableTh
                  field="series"
                  label={t("colSeries")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
                <SortableTh
                  field="subscribed"
                  label={t("subscriptions.colSubscribed")}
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
                <SortableTh
                  field="new"
                  label={t("subscriptions.colNew")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {pageItems.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <Checkbox
                      checked={selected.has(item.id)}
                      onChange={(event) => toggle(item.id, event.currentTarget.checked)}
                      aria-label={item.name}
                    />
                  </Table.Td>
                  <Table.Td>
                    {item.series.length > 0 ? (
                      <Stack gap={2}>
                        {item.series.map((series) => (
                          <Link
                            key={series.id}
                            to="/series-gaps/$facetId"
                            params={{ facetId: String(series.id) }}
                            search={{ tab: "subscriptions", ...here }}
                            style={{ textDecoration: "none" }}
                          >
                            <Anchor component="span" size="sm">
                              {series.name}
                            </Anchor>
                          </Link>
                        ))}
                      </Stack>
                    ) : (
                      <Link
                        to="/series-gaps/catalog/$catalogId"
                        params={{ catalogId: String(item.id) }}
                        search={{ tab: "subscriptions", ...here }}
                        style={{ textDecoration: "none" }}
                      >
                        <Anchor component="span" size="sm">
                          {item.name}
                        </Anchor>
                      </Link>
                    )}
                  </Table.Td>
                  <Table.Td>
                    {item.subscribed_at ? (
                      <Text size="xs" c="dimmed">
                        {new Date(item.subscribed_at).toLocaleDateString()}
                      </Text>
                    ) : (
                      <Text size="xs" c="dimmed">
                        {t("subscriptions.notSubscribed")}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Stack gap={2}>
                      <Text size="xs" c="dimmed">
                        {item.refreshed_at
                          ? new Date(item.refreshed_at).toLocaleString()
                          : t("neverRefreshed")}
                      </Text>
                      {item.error && (
                        <Text size="xs" c={toneColor("danger")}>
                          {t("section.refreshError", { reason: item.error })}
                        </Text>
                      )}
                    </Stack>
                  </Table.Td>
                  <Table.Td>
                    {item.counts.new > 0 ? (
                      <CountBadge count={item.counts.new} color={toneColor("warning")} />
                    ) : (
                      <Text size="xs" c="dimmed">
                        0
                      </Text>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {total > 0 && selectedFiltered.length > 0 && (
        <Text size="sm" data-testid="selection-hint">
          {selectedFiltered.length === total
            ? t("subscriptions.allSelected", { num: total })
            : t("subscriptions.selected", { num: selectedFiltered.length })}{" "}
          {selectedFiltered.length === total ? (
            <Anchor
              component="button"
              type="button"
              size="sm"
              onClick={() => setSelected(new Set())}
            >
              {t("subscriptions.clearSelection")}
            </Anchor>
          ) : (
            allChecked &&
            total > pageItems.length && (
              <Anchor
                component="button"
                type="button"
                size="sm"
                onClick={() => setSelected(new Set(filteredIds))}
              >
                {t("subscriptions.selectAllFiltered", { num: total })}
              </Anchor>
            )
          )}
        </Text>
      )}
      <ListPagination totalPages={totalPages} page={currentPage} onChange={setPage} />
    </Stack>
  );
}
