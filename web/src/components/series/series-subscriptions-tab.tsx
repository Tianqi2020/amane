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
  Switch,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconBellMinus, IconBellPlus, IconClockPlay, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useMemo, useState, type ReactNode } from "react";
import { SortableTh } from "@/components/common/sortable-th";
import { useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listSchedulesOptions,
  listSeriesCatalogsOptions,
  setSeriesCatalogsSubscriptionMutation,
  submitTaskMutation,
  triggerScheduleMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesCatalogItem } from "@/client/types.gen";
import { CountBadge } from "@/components/common/count-badge";
import { EmptyState } from "@/components/common/empty-state";
import { ListPagination } from "@/components/common/list-pagination";
import { CronSummary } from "@/components/cron-picker";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { invalidateSeriesQueries } from "./series-queries";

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

const PAGE_SIZE = 50;

const SORT_FIELDS = ["series", "subscribed", "refreshed", "new"] as const;
type SortField = (typeof SORT_FIELDS)[number];
const SORT_ACCESSORS: SortAccessors<SeriesCatalogItem, SortField> = {
  series: (item) => item.series[0]?.name ?? item.name,
  subscribed: (item) => item.subscribed_at,
  refreshed: (item) => item.refreshed_at,
  new: (item) => item.counts.new,
};

function matchesQuery(item: SeriesCatalogItem, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (needle === "") return true;
  return [item.name, ...item.series.map((series) => series.name)].some((name) =>
    name.toLowerCase().includes(needle),
  );
}

/** 「订阅」页签: 全部清单, 批量加入 / 移出订阅. */
export function SeriesSubscriptionsTab() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery(listSeriesCatalogsOptions());
  const [query, setQuery] = useState("");
  const [onlySubscribed, setOnlySubscribed] = useState(false);
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);

  const filtered = useMemo(
    () =>
      (data?.items ?? []).filter(
        (item) => matchesQuery(item, query) && (!onlySubscribed || item.subscribed),
      ),
    [data, query, onlySubscribed],
  );
  const visible = useSortedRows(filtered, SORT_ACCESSORS, sortBy, order);
  const totalPages = Math.max(1, Math.ceil(visible.length / PAGE_SIZE));
  const currentPage = Math.min(page, totalPages);
  const pageItems = visible.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);
  const selectedVisible = visible.filter((item) => selected.has(item.id));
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
      body: { catalog_ids: selectedVisible.map((item) => item.id), subscribed },
    });
  }

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("subscriptions.description")}
      </Text>
      <RefreshScheduleRow />
      <Group gap="sm" wrap="wrap">
        <TextInput
          placeholder={t("subscriptions.search")}
          value={query}
          onChange={(event) => {
            setQuery(event.currentTarget.value);
            setPage(1);
          }}
          size="sm"
          w={260}
          maw="100%"
        />
        <Switch
          label={t("subscriptions.onlySubscribed")}
          checked={onlySubscribed}
          onChange={(event) => {
            setOnlySubscribed(event.currentTarget.checked);
            setPage(1);
          }}
        />
        <Group gap="xs" ml="auto" wrap="wrap">
          <Button
            size="sm"
            variant="light"
            leftSection={<IconBellPlus size={14} />}
            disabled={selectedVisible.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(true)}
          >
            {t("subscriptions.subscribe", { num: selectedVisible.length })}
          </Button>
          <Button
            size="sm"
            variant="light"
            color="gray"
            leftSection={<IconBellMinus size={14} />}
            disabled={selectedVisible.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(false)}
          >
            {t("subscriptions.unsubscribe", { num: selectedVisible.length })}
          </Button>
        </Group>
      </Group>

      {isLoading && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {!isLoading && visible.length === 0 && (
        <EmptyState
          variant={(data?.items ?? []).length > 0 ? "filtered" : "empty"}
          message={(data?.items ?? []).length > 0 ? undefined : t("subscriptions.empty")}
          onClearFilters={() => {
            setQuery("");
            setOnlySubscribed(false);
            setPage(1);
          }}
        />
      )}
      {visible.length > 0 && (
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
                            search={{ tab: "subscriptions" }}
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
                        search={{ tab: "subscriptions" }}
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
      {visible.length > 0 && selectedVisible.length > 0 && (
        <Text size="sm" data-testid="selection-hint">
          {selectedVisible.length === visible.length
            ? t("subscriptions.allSelected", { num: visible.length })
            : t("subscriptions.selected", { num: selectedVisible.length })}{" "}
          {selectedVisible.length === visible.length ? (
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
            visible.length > pageItems.length && (
              <Anchor
                component="button"
                type="button"
                size="sm"
                onClick={() => setSelected(new Set(visible.map((item) => item.id)))}
              >
                {t("subscriptions.selectAllFiltered", { num: visible.length })}
              </Anchor>
            )
          )}
        </Text>
      )}
      <ListPagination totalPages={totalPages} page={currentPage} onChange={setPage} />
    </Stack>
  );
}
