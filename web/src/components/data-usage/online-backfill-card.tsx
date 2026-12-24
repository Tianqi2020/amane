// (fork) 缺项补问: 还剩多少、各站卡在哪、停下的片和原因; 发起 (可填每天份额)、停止、重试.
import { Alert, Button, Group, NumberInput, Paper, Stack, Table, Text, Title } from "@mantine/core";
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
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

type Blocked = "paused" | "unavailable" | "budget";

export function OnlineBackfillCard() {
  const { t } = useTranslation("dataUsage");
  const [share, setShare] = useState<number | string>("");
  const { data, error } = useQuery(getBackfillStatusOptions());
  const invalidates = [getBackfillStatusQueryKey()];
  const start = useAppMutation({ mutationOptions: startBackfillMutation(), invalidates });
  const stop = useAppMutation({ mutationOptions: stopBackfillMutation(), invalidates });
  const retry = useAppMutation({ mutationOptions: retryBackfillMutation(), invalidates });

  return (
    <Paper withBorder p="md">
      <Stack gap="xs">
        <Title order={5}>{t("backfill.title")}</Title>
        <Text size="xs" c="dimmed">
          {t("backfill.hint")}
        </Text>
        {error ? (
          <Alert color={toneColor("danger")} variant="light">
            {extractErrorMessage(error, t("backfill.loadError"))}
          </Alert>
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
                loading={start.isPending}
                onClick={() =>
                  start.mutate({
                    body: { daily_share: typeof share === "number" ? share : null },
                  })
                }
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
                        .map(([site, reason]) => (reason ? `${site}: ${reason}` : site))
                        .join(" · ")}
                    </Text>
                  </Group>
                ))}
              </Stack>
            ) : null}
          </>
        ) : null}
      </Stack>
    </Paper>
  );
}
