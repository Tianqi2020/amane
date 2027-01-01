import { Button, Center, Group, Loader, Paper, Stack, Table, Text, Title } from "@mantine/core";
import { IconPlayerPause, IconPlayerPlay, IconPlayerStop, IconRefresh } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { Cloud115Category, Cloud115Status } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { CLOUD115_CATEGORIES } from "@/lib/exhaustive-maps";
import { toneColor } from "@/lib/ui-colors";
import { useSearchUpdater } from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { formatTime, useStoppedLabel } from "./format";
import { LoginStatusCard } from "./login-status-card";
import { QueryError } from "@/components/common/query-error";
import { ScopeCard } from "./scope-card";
import { useCloud115Status, useCloud115Tasks } from "./use-cloud115";

export function Cloud115OverviewTab() {
  const status = useCloud115Status();
  if (status.error)
    return <QueryError error={status.error} onRetry={() => void status.refetch()} />;
  if (!status.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const data = status.data;
  return (
    <Stack gap="lg">
      <LoginStatusCard login={data.login ?? null} />
      <ScopeCard status={data} />
      <ScanCard status={data} />
      {data.scan != null && <ReportCard status={data} />}
    </Stack>
  );
}

function ScanCard({ status }: { status: Cloud115Status }) {
  const { t } = useTranslation("cloud115");
  const stoppedLabel = useStoppedLabel();
  const { scan: submit, stopScan } = useCloud115Tasks();
  const scan = status.scan ?? null;
  const unfinished = scan !== null && scan.finished_at == null;
  const paused = unfinished && scan.stopped === "paused";
  const abandoned = scan?.stopped === "abandoned";
  const loggedIn = status.login != null;
  const chosen = status.include_paths.length > 0;
  const pending = submit.isPending || stopScan.isPending;
  const counts = { dirs: scan?.dirs_listed ?? 0, entries: scan?.entries_seen ?? 0 };
  const line = status.scan_held
    ? t("scan.held")
    : status.scanning
      ? status.last_scan?.status === "queued"
        ? t("scan.queued")
        : t("scan.running", counts)
      : scan === null
        ? t("scan.never")
        : abandoned
          ? t("scan.abandoned")
          : paused
            ? t("scan.paused", counts)
            : unfinished
              ? t("scan.unfinished", counts)
              : t("scan.finished", { ...counts, time: formatTime(scan.finished_at) });
  const ask = (key: "restart" | "abandon", run: () => void) => {
    void confirm({
      title: t(`scan.${key}`),
      message: t(`scan.${key}Confirm`),
      confirmLabel: t(`scan.${key}`),
      danger: false,
    }).then((ok) => {
      if (ok) run();
    });
  };
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
          <Stack gap={2} style={{ flex: "1 1 18rem", minWidth: 0 }}>
            <Title order={4}>{t("scan.title")}</Title>
            <Text size="sm" c="dimmed">
              {t("scan.hint")}
            </Text>
          </Stack>
          <Group gap="xs" style={{ flexShrink: 0 }}>
            {(status.scanning || unfinished) && (
              <>
                <Button
                  size="sm"
                  variant="default"
                  leftSection={<IconPlayerStop size={16} />}
                  disabled={pending || status.applying}
                  onClick={() => ask("abandon", () => stopScan.mutate({ body: { abandon: true } }))}
                >
                  {t("scan.abandon")}
                </Button>
                <Button
                  size="sm"
                  variant="default"
                  leftSection={<IconRefresh size={16} />}
                  disabled={!loggedIn || !chosen || pending || status.applying}
                  onClick={() => ask("restart", () => submit.mutate({ body: { restart: true } }))}
                >
                  {t("scan.restart")}
                </Button>
              </>
            )}
            {status.scanning ? (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconPlayerPause size={16} />}
                loading={stopScan.isPending}
                disabled={submit.isPending}
                onClick={() => stopScan.mutate({ body: { abandon: false } })}
              >
                {t("scan.pause")}
              </Button>
            ) : (
              <Button
                size="sm"
                leftSection={<IconPlayerPlay size={16} />}
                loading={submit.isPending}
                disabled={!loggedIn || !chosen || stopScan.isPending || status.applying}
                onClick={() => submit.mutate({ body: { restart: false } })}
              >
                {t(
                  scan === null || abandoned
                    ? "scan.start"
                    : unfinished
                      ? "scan.resume"
                      : "scan.again",
                )}
              </Button>
            )}
          </Group>
        </Group>
        <Text size="sm" data-testid="cloud115-scan-line">
          {line}
        </Text>
        {!status.scanning && unfinished && !paused && scan.stopped != null && (
          <Text size="sm" c={toneColor("warning")}>
            {t("scan.lastStopped", { reason: stoppedLabel(scan.stopped) })}
          </Text>
        )}
        {scan !== null && !unfinished && !abandoned && status.unlisted_paths.length > 0 && (
          <Group gap="sm" wrap="wrap">
            <Text size="sm" c={toneColor("warning")} data-testid="cloud115-scan-outdated">
              {t("scan.outdated", { count: status.unlisted_paths.length })}
            </Text>
            <Button
              size="compact-sm"
              variant="light"
              style={{ flexShrink: 0 }}
              disabled={!loggedIn || pending || status.scanning || status.applying}
              onClick={() => submit.mutate({ body: { only_new: true } })}
            >
              {t("scan.onlyNew")}
            </Button>
          </Group>
        )}
        {(!loggedIn || !chosen) && (
          <Text size="sm" c={toneColor("warning")}>
            {t(loggedIn ? "scan.needScope" : "scan.needLogin")}
          </Text>
        )}
      </Stack>
    </Paper>
  );
}

function ReportCard({ status }: { status: Cloud115Status }) {
  const { t } = useTranslation("cloud115");
  const patchSearch = useSearchUpdater();
  const open = (search: { category?: Cloud115Category; state?: "unrecognized" }) =>
    patchSearch({
      tab: "files",
      page: undefined,
      category: undefined,
      state: undefined,
      ...search,
    });
  const rows = CLOUD115_CATEGORIES.map((category) => ({
    category,
    total: status.categories[category],
  })).filter((row) => (row.total?.count ?? 0) > 0);
  const facts = [
    { label: t("report.recognized"), value: status.videos_recognized },
    { label: t("report.unrecognized"), value: status.videos_unrecognized, unrecognized: true },
    { label: t("report.inLibrary"), value: status.videos_in_library },
    { label: t("report.films"), value: status.library_films_with_original },
  ];
  return (
    <Paper withBorder radius="md" p="md">
      <Stack gap="md">
        <Title order={4}>{t("report.title")}</Title>
        <Group gap="xl" align="flex-start" wrap="wrap">
          <Table.ScrollContainer minWidth={300} style={{ flex: "1 1 20rem" }}>
            <Table verticalSpacing={4}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("report.category")}</Table.Th>
                  <Table.Th ta="right">{t("report.count")}</Table.Th>
                  <Table.Th ta="right">{t("report.size")}</Table.Th>
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {rows.map(({ category, total }) => (
                  <Table.Tr key={category}>
                    <Table.Td>{t(`category.${category}`)}</Table.Td>
                    <Table.Td ta="right">{total?.count ?? 0}</Table.Td>
                    <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
                      {category === "dir" ? "" : formatFileSize(total?.size)}
                    </Table.Td>
                    <Table.Td ta="right">
                      <Button size="compact-xs" variant="light" onClick={() => open({ category })}>
                        {t("report.browse")}
                      </Button>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
          <Table.ScrollContainer minWidth={260} style={{ flex: "1 1 18rem" }}>
            <Table verticalSpacing={4}>
              <Table.Tbody>
                {facts.map((fact) => (
                  <Table.Tr key={fact.label}>
                    <Table.Td>{fact.label}</Table.Td>
                    <Table.Td ta="right">{fact.value}</Table.Td>
                    <Table.Td ta="right">
                      {fact.unrecognized === true && fact.value > 0 && (
                        <Button
                          size="compact-xs"
                          variant="light"
                          onClick={() => open({ state: "unrecognized" })}
                        >
                          {t("report.browse")}
                        </Button>
                      )}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </Group>
      </Stack>
    </Paper>
  );
}
