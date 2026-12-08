import { Alert, Anchor, Button, Group, Loader, Stack, Table, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCheck, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  listSeriesCatalogsOptions,
  listSeriesCatalogsQueryKey,
  markSeriesWorksSeenMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesCatalogItem, SeriesCatalogSeries } from "@/client/types.gen";
import { SeriesCounts } from "@/components/series/series-counts";
import { extractErrorMessage } from "@/lib/api-error";

export const Route = createFileRoute("/series-gaps")({ component: SeriesGapsPage });

function SeriesLink({ series }: { series: SeriesCatalogSeries }) {
  return (
    <Link
      to="/catalog/$kind/$facetId"
      params={{ kind: "series", facetId: String(series.id) }}
      style={{ textDecoration: "none" }}
    >
      <Anchor component="span" size="sm">
        {series.name}
      </Anchor>
    </Link>
  );
}

function SeriesGapsPage() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const { data, isLoading } = useQuery(listSeriesCatalogsOptions());
  const items = data?.items ?? [];
  const unresolved = data?.unresolved ?? [];

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const refreshAll = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => notifications.show({ message: t("refreshQueued"), color: "blue" }),
    onError,
  });
  const markSeen = useMutation({
    ...markSeriesWorksSeenMutation(),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: listSeriesCatalogsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "getSeriesCatalogBySeries" }] });
      notifications.show({ message: t("markSeenDone"), color: "teal" });
    },
    onError,
  });

  function seriesCells(item: SeriesCatalogItem) {
    return item.series.length > 0 ? (
      <Stack gap={2}>
        {item.series.map((series) => (
          <SeriesLink key={series.id} series={series} />
        ))}
      </Stack>
    ) : (
      <Text size="sm">{item.name}</Text>
    );
  }

  return (
    <Stack gap="md">
      <Group justify="space-between" align="flex-start" wrap="wrap">
        <Stack gap={2}>
          <Title order={2}>{t("title")}</Title>
          <Text size="sm" c="dimmed">
            {t("description")}
          </Text>
        </Stack>
        <Button
          leftSection={<IconRefresh size={16} />}
          loading={refreshAll.isPending}
          onClick={() => refreshAll.mutate({ body: { type: "series_refresh" } })}
        >
          {t("refreshAll")}
        </Button>
      </Group>

      {isLoading && <Loader size="sm" />}
      {!isLoading && items.length === 0 && (
        <Text size="sm" c="dimmed">
          {t("empty")}
        </Text>
      )}
      {items.length > 0 && (
        <Table.ScrollContainer minWidth={640}>
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("colSeries")}</Table.Th>
                <Table.Th>{t("colError")}</Table.Th>
                <Table.Th>{t("colRefreshed")}</Table.Th>
                <Table.Th>{t("colActions")}</Table.Th>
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
                        color="orange"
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
          <Alert variant="light" color="gray">
            {t("unresolvedHint")}
          </Alert>
          <Table verticalSpacing="xs">
            <Table.Tbody>
              {unresolved.map((item) => (
                <Table.Tr key={item.series.id}>
                  <Table.Td>
                    <SeriesLink series={item.series} />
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
