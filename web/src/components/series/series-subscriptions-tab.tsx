import {
  Anchor,
  Badge,
  Button,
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
import { Link } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  listSchedulesOptions,
  listSeriesCatalogsOptions,
  setSeriesCatalogsSubscriptionMutation,
  submitTaskMutation,
  triggerScheduleMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesCatalogItem } from "@/client/types.gen";
import { CronSummary } from "@/components/cron-picker";
import { extractErrorMessage } from "@/lib/api-error";
import { invalidateSeriesQueries } from "./series-queries";

/** 订阅页签顶部: 订阅刷新的定时任务 (周期在「定时任务」页调整); 没有时给一个立即刷新按钮. */
function RefreshScheduleRow() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const { data } = useQuery(listSchedulesOptions());
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const trigger = useMutation({
    ...triggerScheduleMutation(),
    onSuccess: () => notifications.show({ message: t("refreshQueued"), color: "blue" }),
    onError,
  });
  const refreshNow = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => notifications.show({ message: t("refreshQueued"), color: "blue" }),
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
              <Anchor component={Link} to="/schedules" size="sm">
                {t("subscriptions.adjustSchedule")}
              </Anchor>
            </Group>
          </Group>
        )}
        {schedules.map((schedule) => (
          <Group key={schedule.id} justify="space-between" wrap="wrap">
            <Group gap="xs">
              <Badge variant="light" color={schedule.enabled ? "teal" : "gray"}>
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
              <Anchor component={Link} to="/schedules" size="sm">
                {t("subscriptions.adjustSchedule")}
              </Anchor>
            </Group>
          </Group>
        ))}
      </Stack>
    </Paper>
  );
}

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

  const visible = useMemo(
    () =>
      (data?.items ?? []).filter(
        (item) => matchesQuery(item, query) && (!onlySubscribed || item.subscribed),
      ),
    [data, query, onlySubscribed],
  );
  const selectedVisible = visible.filter((item) => selected.has(item.id));
  const allChecked = visible.length > 0 && selectedVisible.length === visible.length;

  const setSubscribed = useMutation({
    ...setSeriesCatalogsSubscriptionMutation(),
    onSuccess: (_res, vars) => {
      invalidateSeriesQueries(queryClient);
      setSelected(new Set());
      notifications.show({
        message: vars.body.subscribed
          ? t("subscriptions.subscribedDone")
          : t("subscriptions.unsubscribedDone"),
        color: "teal",
      });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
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
          onChange={(event) => setQuery(event.currentTarget.value)}
          w={260}
        />
        <Switch
          label={t("subscriptions.onlySubscribed")}
          checked={onlySubscribed}
          onChange={(event) => setOnlySubscribed(event.currentTarget.checked)}
        />
        <Group gap="xs" ml="auto">
          <Button
            size="xs"
            variant="light"
            leftSection={<IconBellPlus size={14} />}
            disabled={selectedVisible.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(true)}
          >
            {t("subscriptions.subscribe")}
          </Button>
          <Button
            size="xs"
            variant="light"
            color="gray"
            leftSection={<IconBellMinus size={14} />}
            disabled={selectedVisible.length === 0}
            loading={setSubscribed.isPending}
            onClick={() => apply(false)}
          >
            {t("subscriptions.unsubscribe")}
          </Button>
        </Group>
      </Group>

      {isLoading && <Loader size="sm" />}
      {!isLoading && visible.length === 0 && (
        <Text size="sm" c="dimmed">
          {t("subscriptions.empty")}
        </Text>
      )}
      {visible.length > 0 && (
        <Table.ScrollContainer minWidth={720}>
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox
                    checked={allChecked}
                    indeterminate={selectedVisible.length > 0 && !allChecked}
                    onChange={(event) =>
                      setSelected(
                        event.currentTarget.checked
                          ? new Set(visible.map((item) => item.id))
                          : new Set(),
                      )
                    }
                    aria-label={t("subscriptions.selectAll")}
                  />
                </Table.Th>
                <Table.Th>{t("colSeries")}</Table.Th>
                <Table.Th>{t("subscriptions.colSubscribed")}</Table.Th>
                <Table.Th>{t("colRefreshed")}</Table.Th>
                <Table.Th>{t("subscriptions.colNew")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {visible.map((item) => (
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
                            to="/catalog/$kind/$facetId"
                            params={{ kind: "series", facetId: String(series.id) }}
                            style={{ textDecoration: "none" }}
                          >
                            <Anchor component="span" size="sm">
                              {series.name}
                            </Anchor>
                          </Link>
                        ))}
                      </Stack>
                    ) : (
                      <Text size="sm">{item.name}</Text>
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
                        <Text size="xs" c="red">
                          {t("section.refreshError", { reason: item.error })}
                        </Text>
                      )}
                    </Stack>
                  </Table.Td>
                  <Table.Td>
                    {item.counts.new > 0 ? (
                      <Badge variant="filled" color="orange">
                        {item.counts.new}
                      </Badge>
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
    </Stack>
  );
}
