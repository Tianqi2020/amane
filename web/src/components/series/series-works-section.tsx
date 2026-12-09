import {
  AspectRatio,
  Badge,
  Box,
  Button,
  Card,
  Group,
  Loader,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconBell, IconBellCheck, IconCheck, IconDownload, IconRefresh } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  batchSubmitTasksMutation,
  getSeriesCatalogBySeriesOptions,
  markSeriesWorksSeenMutation,
  setSeriesSubscriptionMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesWorkItem, SeriesWorkStatus } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { formatReleaseYearMonth } from "@/lib/format-release";
import { SeriesCounts } from "./series-counts";
import { invalidateSeriesQueries } from "./series-queries";

const STATUS_COLOR = exhaustiveRecord<SeriesWorkStatus>()({
  owned: "teal",
  metadata_only: "blue",
  missing: "red",
});

const STATUS_I18N_KEY = exhaustiveRecord<SeriesWorkStatus>()({
  owned: "status.owned",
  metadata_only: "status.metadata_only",
  missing: "status.missing",
} as const satisfies Record<SeriesWorkStatus, ParseKeys<"seriesGaps">>);

const COVER_RATIO = 3 / 2;

/** 缺片且来源仍给出的作品才允许刮削; 来源已无的与限定版不计入「缺的全部」. */
function isScrapable(work: SeriesWorkItem): boolean {
  return work.status === "missing" && work.in_source && !work.limited;
}

function WorkCard({
  work,
  onScrape,
  scraping,
}: {
  work: SeriesWorkItem;
  onScrape: (number: string) => void;
  scraping: boolean;
}) {
  const { t } = useTranslation("seriesGaps");
  const [errored, setErrored] = useState(false);
  const release = formatReleaseYearMonth(work.release);
  return (
    <Card padding={0} radius="md" withBorder style={{ overflow: "hidden" }}>
      <Box pos="relative">
        <AspectRatio ratio={COVER_RATIO}>
          {work.cover_url && !errored ? (
            // 缺片不下载 Resource: 外链封面直接由浏览器加载, 不经 /api/resources/proxy.
            <img
              src={work.cover_url}
              alt={work.number}
              loading="lazy"
              referrerPolicy="no-referrer"
              style={{ objectFit: "cover" }}
              onError={() => setErrored(true)}
            />
          ) : (
            <Box bg="var(--mantine-color-default-hover)" style={{ display: "grid" }}>
              <Text size="sm" ff="monospace" c="dimmed" ta="center" style={{ placeSelf: "center" }}>
                {work.number}
              </Text>
            </Box>
          )}
        </AspectRatio>
        <Group gap={4} pos="absolute" top={6} left={6}>
          <Badge size="sm" color={STATUS_COLOR[work.status]} variant="filled">
            {t(STATUS_I18N_KEY[work.status])}
          </Badge>
          {work.limited && (
            <Badge size="sm" color="grape" variant="filled">
              {t("limited")}
            </Badge>
          )}
          {work.is_new && (
            <Badge size="sm" color="orange" variant="filled">
              {t("new")}
            </Badge>
          )}
        </Group>
      </Box>
      <Stack gap={4} p="xs">
        <Group gap="xs" justify="space-between" wrap="nowrap">
          <Text size="sm" fw={600} ff="monospace">
            {work.number}
          </Text>
          {release && (
            <Text size="xs" c="dimmed">
              {release}
            </Text>
          )}
        </Group>
        {work.title && (
          <Text size="xs" lineClamp={2}>
            {work.title}
          </Text>
        )}
        {work.actors.length > 0 && (
          <Text size="xs" c="dimmed" lineClamp={1}>
            {work.actors.join(" / ")}
          </Text>
        )}
        {!work.in_source && (
          <Text size="xs" c="yellow">
            {t("notInSource")}
          </Text>
        )}
        {isScrapable(work) && (
          <Button
            size="compact-xs"
            variant="light"
            leftSection={<IconDownload size={12} />}
            loading={scraping}
            onClick={() => onScrape(work.number)}
          >
            {t("section.scrape")}
          </Button>
        )}
      </Stack>
    </Card>
  );
}

/** 系列详情页的「全部作品」区: 来源清单对照本地片库, 缺片可直接刮削成资料. */
export function SeriesWorksSection({ seriesId }: { seriesId: number }) {
  const { t } = useTranslation(["seriesGaps", "common"]);
  const queryClient = useQueryClient();
  const query = getSeriesCatalogBySeriesOptions({ path: { series_id: seriesId } });
  const { data, isLoading } = useQuery(query);
  const catalog = data?.catalog ?? null;
  const [showLimited, setShowLimited] = useState(false);

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });

  const refresh = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => notifications.show({ message: t("refreshQueued"), color: "blue" }),
    onError,
  });
  const markSeen = useMutation({
    ...markSeriesWorksSeenMutation(),
    onSuccess: () => {
      invalidateSeriesQueries(queryClient);
      notifications.show({ message: t("markSeenDone"), color: "teal" });
    },
    onError,
  });
  const subscription = useMutation({
    ...setSeriesSubscriptionMutation(),
    onSuccess: (res, vars) => {
      invalidateSeriesQueries(queryClient);
      notifications.show({
        message:
          res.task_id != null
            ? t("section.subscribeSearching")
            : vars.body.subscribed
              ? t("subscriptions.subscribedDone")
              : t("subscriptions.unsubscribedDone"),
        color: "teal",
      });
    },
    onError,
  });
  const scrape = useMutation({
    ...batchSubmitTasksMutation(),
    onSuccess: (res) =>
      notifications.show({
        message: t("section.scrapeQueued", { count: res.submitted }),
        color: "blue",
      }),
    onError,
  });

  function scrapeNumbers(numbers: string[]) {
    scrape.mutate({
      body: { submissions: numbers.map((number) => ({ type: "scrape" as const, number })) },
    });
  }

  const allWorks = catalog?.works ?? [];
  const works = showLimited ? allWorks : allWorks.filter((work) => !work.limited);
  const scrapable = allWorks.filter(isScrapable);

  return (
    <Stack gap="xs">
      <Group gap="xs" align="center" justify="space-between" wrap="wrap">
        <Group gap="xs" align="center">
          <Title order={3}>{t("section.title")}</Title>
          {catalog && <SeriesCounts counts={catalog.counts} />}
        </Group>
        <Group gap="xs">
          {catalog && catalog.counts.new > 0 && (
            <Button
              size="xs"
              variant="light"
              color="orange"
              leftSection={<IconCheck size={14} />}
              loading={markSeen.isPending}
              onClick={() => markSeen.mutate({ body: { catalog_ids: [catalog.id] } })}
            >
              {t("markSeen")}
            </Button>
          )}
          {scrapable.length > 0 && (
            <Button
              size="xs"
              variant="light"
              leftSection={<IconDownload size={14} />}
              loading={scrape.isPending}
              onClick={() => scrapeNumbers(scrapable.map((work) => work.number))}
            >
              {t("section.scrapeAll", { count: scrapable.length })}
            </Button>
          )}
          <Button
            size="xs"
            variant={catalog?.subscribed ? "filled" : "light"}
            color={catalog?.subscribed ? "orange" : undefined}
            leftSection={catalog?.subscribed ? <IconBellCheck size={14} /> : <IconBell size={14} />}
            loading={subscription.isPending}
            onClick={() =>
              subscription.mutate({
                path: { series_id: seriesId },
                body: { subscribed: !catalog?.subscribed },
              })
            }
          >
            {catalog?.subscribed ? t("section.subscribed") : t("section.subscribe")}
          </Button>
          <Button
            size="xs"
            variant="light"
            leftSection={<IconRefresh size={14} />}
            loading={refresh.isPending}
            onClick={() =>
              refresh.mutate({ body: { type: "series_refresh", series_id: seriesId } })
            }
          >
            {t("section.refresh")}
          </Button>
        </Group>
      </Group>

      {catalog && (
        <Text size="xs" c={catalog.error ? "red" : "dimmed"}>
          {catalog.error
            ? t("section.refreshError", { reason: catalog.error })
            : catalog.refreshed_at
              ? t("refreshedAt", { time: new Date(catalog.refreshed_at).toLocaleString() })
              : t("neverRefreshed")}
        </Text>
      )}

      {catalog && catalog.counts.limited > 0 && (
        <Switch
          size="xs"
          checked={showLimited}
          onChange={(event) => setShowLimited(event.currentTarget.checked)}
          label={t("section.showLimited", { count: catalog.counts.limited })}
        />
      )}

      {isLoading && <Loader size="sm" />}
      {!isLoading && catalog == null && (
        <Text size="sm" c="dimmed">
          {data?.unresolved_reason
            ? t("section.unresolved", { reason: data.unresolved_reason })
            : t("section.noCatalog")}
        </Text>
      )}
      {catalog && allWorks.length === 0 && (
        <Text size="sm" c="dimmed">
          {t("section.empty")}
        </Text>
      )}
      {works.length > 0 && (
        <SimpleGrid cols={{ base: 2, xs: 3, sm: 4, md: 5, lg: 6 }} spacing="sm">
          {works.map((work) => (
            <WorkCard
              key={work.number}
              work={work}
              scraping={scrape.isPending}
              onScrape={(number) => scrapeNumbers([number])}
            />
          ))}
        </SimpleGrid>
      )}
    </Stack>
  );
}
