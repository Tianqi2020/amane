// (fork) 补抓缺的资料: 还剩多少、各站卡在哪、停下的片和原因; 发起 (可限每天次数)、停止、重试.
import {
  Button,
  Center,
  Group,
  Loader,
  NumberInput,
  Paper,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getBackfillStatusOptions,
  getBackfillStatusQueryKey,
  retryBackfillMutation,
  startBackfillMutation,
  stopBackfillMutation,
} from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { NosourceSection } from "@/components/data-usage/nosource-section";
import { SettingsLink } from "@/components/common/settings-link";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";

type Blocked = "paused" | "unavailable" | "budget";

export function OnlineBackfillCard() {
  const { t } = useTranslation(["dataUsage", "tasks"]);
  const [share, setShare] = useState<number | string>("");
  const { data, error, refetch } = useQuery({
    ...getBackfillStatusOptions(),
    // 后端的全库盘点缓存 60 秒, 轮询更密只会让盘点不停重做.
    refetchInterval: (query) => (query.state.data?.running ? 60_000 : false),
  });
  const invalidates = [getBackfillStatusQueryKey()];
  const start = useAppMutation({ mutationOptions: startBackfillMutation(), invalidates });
  const stop = useAppMutation({ mutationOptions: stopBackfillMutation(), invalidates });
  const retry = useAppMutation({ mutationOptions: retryBackfillMutation(), invalidates });

  async function onStart() {
    const ok = await confirm({
      title: t("backfill.start"),
      message: t("backfill.confirmBody"),
      confirmLabel: t("backfill.start"),
      danger: false,
    });
    if (ok) start.mutate({ body: { daily_share: typeof share === "number" ? share : null } });
  }

  return (
    <Paper withBorder p="md">
      <Stack gap="xs">
        <Group justify="space-between" wrap="nowrap">
          <Title order={4}>{t("backfill.title")}</Title>
          <SettingsLink
            variant="text"
            section="sources"
            block="sourceOrder"
            label={t("backfill.settings")}
          />
        </Group>
        <Text size="sm" c="dimmed">
          {t("backfill.hint")}
        </Text>
        {error ? (
          <QueryError
            error={error}
            title={t("backfill.loadError")}
            onRetry={() => void refetch()}
          />
        ) : null}
        {!data && !error ? (
          <Center>
            <Loader size="sm" />
          </Center>
        ) : null}
        {data ? (
          <>
            <Text size="sm">
              {t("backfill.summary", { remaining: data.remaining, asked: data.asked_today })}
            </Text>
            <Text size="sm">
              {data.running
                ? data.daily_share
                  ? t("backfill.runningShare", { share: data.daily_share })
                  : t("backfill.running")
                : t(data.enabled ? "backfill.auto" : "backfill.idle")}
            </Text>
            <Group align="end" gap="xs">
              <NumberInput
                size="xs"
                label={t("backfill.share")}
                min={1}
                allowDecimal={false}
                value={share}
                onChange={setShare}
              />
              <Button
                size="xs"
                variant="default"
                loading={start.isPending}
                onClick={() => void onStart()}
              >
                {t("backfill.start")}
              </Button>
              {data.running ? (
                <Button
                  size="xs"
                  variant="default"
                  loading={stop.isPending}
                  onClick={() => stop.mutate({})}
                >
                  {t("backfill.stop")}
                </Button>
              ) : null}
            </Group>
            {data.sites.length > 0 ? (
              <Table verticalSpacing={4}>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>{t("backfill.columns.site")}</Table.Th>
                    <Table.Th ta="right">{t("backfill.columns.remaining")}</Table.Th>
                    <Table.Th ta="right">{t("backfill.columns.asked")}</Table.Th>
                    <Table.Th>{t("backfill.columns.state")}</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {data.sites.map((site) => (
                    <Table.Tr key={site.site}>
                      <Table.Td>{site.site}</Table.Td>
                      <Table.Td ta="right">{site.remaining}</Table.Td>
                      <Table.Td ta="right">{site.asked_today}</Table.Td>
                      <Table.Td>
                        {site.blocked ? t(`backfill.blocked.${site.blocked as Blocked}`) : "-"}
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            ) : null}
            {data.stopped.length > 0 ? (
              <Stack gap={4}>
                <Group gap="xs">
                  <Text size="sm">{t("backfill.stopped")}</Text>
                  <Button
                    size="compact-xs"
                    variant="default"
                    loading={retry.isPending}
                    onClick={() => retry.mutate({})}
                  >
                    {t("backfill.retry")}
                  </Button>
                </Group>
                {data.stopped.map((film) => (
                  <Group key={film.metadata_id} gap="xs">
                    <Text
                      size="xs"
                      renderRoot={(props) => (
                        <Link
                          {...props}
                          to="/meta/$metadataId"
                          params={{ metadataId: String(film.metadata_id) }}
                        />
                      )}
                    >
                      {film.number}
                    </Text>
                    <Text size="xs" c="dimmed">
                      {Object.entries(film.reasons)
                        .map(([site, reason]) =>
                          reason
                            ? `${site}: ${t(`tasks:reason.${reason}` as never, { defaultValue: reason })}`
                            : site,
                        )
                        .join(" · ")}
                    </Text>
                  </Group>
                ))}
              </Stack>
            ) : null}
            {data.nosource ? <NosourceSection summary={data.nosource} /> : null}
          </>
        ) : null}
      </Stack>
    </Paper>
  );
}
