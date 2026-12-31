import { Button, Card, Center, Group, Loader, SimpleGrid, Stack, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCheck, IconDownload } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  batchSubmitTasksMutation,
  listSeriesAlertsOptions,
  markSeriesWorksSeenMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesAlertItem } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EmptyState } from "@/components/common/empty-state";
import { DownloadBadge } from "@/components/downloads/download-badge";
import { DownloadButton } from "@/components/downloads/download-button";
import { downloadUi } from "@/components/downloads/download-state";
import { useDownloadActions } from "@/components/downloads/use-download-actions";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";
import { seriesWorkRelease } from "@/lib/format-release";
import { invalidateSeriesQueries } from "./series-queries";
import { SeriesWorkCover } from "./series-work-cover";

function AlertCard({
  item,
  onSeen,
  onScrape,
  busy,
}: {
  item: SeriesAlertItem;
  onSeen: (id: number) => void;
  onScrape: (number: string) => void;
  busy: boolean;
}) {
  const { t } = useTranslation("seriesGaps");
  const downloads = useDownloadActions("alerts");
  // 新片都是片库里还没有的作品: 状态按「缺」算
  const ui = downloadUi({
    number: item.number,
    status: "missing",
    discarded: false,
    download: item.download,
  });
  const release = seriesWorkRelease(item);
  return (
    <Card padding={0} radius="md" withBorder h="100%" style={{ overflow: "hidden" }}>
      <SeriesWorkCover work={item} />
      <Stack gap={4} p="xs" flex={1}>
        {ui.badge && (
          <Group gap={4}>
            <DownloadBadge
              kind={ui.badge}
              number={ui.target}
              hasLinks={(item.download?.link_count ?? 0) > 0}
            />
          </Group>
        )}
        <Group gap="xs" justify="space-between" wrap="nowrap">
          <Text size="sm" fw={600} ff="monospace">
            {item.number}
          </Text>
          {release && (
            <Text size="xs" c="dimmed">
              {release.delivery ? t("deliveryStart", { date: release.date }) : release.date}
            </Text>
          )}
        </Group>
        {item.title && (
          <Text size="xs" lineClamp={2}>
            {item.title}
          </Text>
        )}
        <Text size="xs" c="dimmed">
          {t("alerts.firstSeen", {
            time: new Date(item.first_seen_at).toLocaleString(),
          })}
        </Text>
        {/* 下载角标、标题可有可无: 按钮行贴卡片底部, 同一行的卡片按钮对齐 */}
        <Group gap={6} mt="auto">
          <Button
            size="compact-xs"
            variant="light"
            leftSection={<IconDownload size={12} />}
            disabled={busy}
            onClick={() => onScrape(item.number)}
          >
            {t("section.scrape")}
          </Button>
          <Button
            size="compact-xs"
            variant="subtle"
            color="gray"
            leftSection={<IconCheck size={12} />}
            disabled={busy}
            onClick={() => onSeen(item.id)}
          >
            {t("alerts.markRead")}
          </Button>
          {ui.action !== "none" && (
            <DownloadButton
              action={ui.action}
              loading={downloads.adding || downloads.canceling}
              onClick={() =>
                ui.action === "cancel" ? downloads.cancel([ui.target]) : downloads.add([ui.target])
              }
            />
          )}
        </Group>
      </Stack>
    </Card>
  );
}

/** 「新片」页签: 订阅的系列里新出现、本地还没有的作品, 按系列分组. */
export function SeriesAlertsTab() {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const query = useQuery(listSeriesAlertsOptions());
  const { data, isLoading } = query;
  const items = data?.items ?? [];

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const markSeen = useMutation({
    ...markSeriesWorksSeenMutation(),
    onSuccess: () => invalidateSeriesQueries(queryClient),
    onError,
  });
  const scrape = useMutation({
    ...batchSubmitTasksMutation(),
    onSuccess: (res) =>
      notifications.show({
        message: t("section.scrapeQueued", { count: res.submitted }),
        color: notificationColor("submitted"),
      }),
    onError,
  });

  const groups = new Map<
    number,
    {
      name: string;
      seriesIds: SeriesAlertItem["series"];
      items: SeriesAlertItem[];
    }
  >();
  for (const item of items) {
    const group = groups.get(item.catalog_id) ?? {
      name: item.catalog_name,
      seriesIds: item.series,
      items: [],
    };
    group.items.push(item);
    groups.set(item.catalog_id, group);
  }
  const busy = markSeen.isPending;

  return (
    <Stack gap="md">
      <Group justify="space-between" wrap="wrap">
        <Text size="sm" c="dimmed">
          {t("alerts.description")}
        </Text>
        {items.length > 0 && (
          <Button
            size="sm"
            variant="light"
            leftSection={<IconCheck size={14} />}
            loading={markSeen.isPending}
            onClick={() => markSeen.mutate({ body: { work_ids: items.map((item) => item.id) } })}
          >
            {t("alerts.markAllRead")}
          </Button>
        )}
      </Group>
      {isLoading && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {query.isError && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {!isLoading && !query.isError && items.length === 0 && (
        <EmptyState message={t("alerts.empty")} />
      )}
      {[...groups.entries()].map(([catalogId, group]) => (
        <Stack key={catalogId} gap="xs">
          <Group justify="space-between">
            <Group gap="xs">
              <Title order={4}>
                {group.seriesIds.length > 0 ? (
                  <Link
                    to="/series-gaps/$facetId"
                    params={{ facetId: String(group.seriesIds[0]?.id) }}
                    search={{ tab: "new" }}
                    style={{ color: "inherit", textDecoration: "none" }}
                  >
                    {group.seriesIds[0]?.name}
                  </Link>
                ) : (
                  <Link
                    to="/series-gaps/catalog/$catalogId"
                    params={{ catalogId: String(catalogId) }}
                    search={{ tab: "new" }}
                    style={{ color: "inherit", textDecoration: "none" }}
                  >
                    {group.name}
                  </Link>
                )}
              </Title>
              <Text size="xs" c="dimmed">
                {t("alerts.groupCount", { count: group.items.length })}
              </Text>
            </Group>
            <Button
              size="compact-xs"
              variant="subtle"
              color="gray"
              style={{ flexShrink: 0 }}
              leftSection={<IconCheck size={12} />}
              disabled={busy}
              onClick={() =>
                markSeen.mutate({
                  body: { work_ids: group.items.map((item) => item.id) },
                })
              }
            >
              {t("alerts.markGroupRead")}
            </Button>
          </Group>
          <SimpleGrid cols={{ base: 2, xs: 3, sm: 4, md: 5, lg: 6 }} spacing="sm">
            {group.items.map((item) => (
              <AlertCard
                key={item.id}
                item={item}
                busy={busy}
                onSeen={(id) => markSeen.mutate({ body: { work_ids: [id] } })}
                onScrape={(number) =>
                  scrape.mutate({
                    body: {
                      submissions: [{ type: "scrape" as const, number }],
                    },
                  })
                }
              />
            ))}
          </SimpleGrid>
        </Stack>
      ))}
    </Stack>
  );
}
