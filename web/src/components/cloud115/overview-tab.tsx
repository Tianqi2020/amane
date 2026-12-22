import { Button, Center, Group, Loader, Paper, Stack, Table, Text, Title } from "@mantine/core";
import { IconPlayerPlay, IconRefresh } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { Cloud115Category, Cloud115Status } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { CLOUD115_CATEGORIES } from "@/lib/exhaustive-maps";
import { toneColor } from "@/lib/ui-colors";
import { useSearchUpdater } from "@/lib/url-state";
import { formatFileSize } from "@/lib/utils";
import { formatTime, useStoppedLabel } from "./format";
import { LoginCard } from "./login-card";
import { QueryError } from "./query-error";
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
      <LoginCard
        login={data.login ?? null}
        loginApp={data.login_app}
        passwordSaved={data.password_saved}
      />
      <ScanCard status={data} />
      {data.scan != null && <ReportCard status={data} />}
    </Stack>
  );
}

function ScanCard({ status }: { status: Cloud115Status }) {
  const { t } = useTranslation("cloud115");
  const stoppedLabel = useStoppedLabel();
  const { scan: submit } = useCloud115Tasks();
  const scan = status.scan ?? null;
  const unfinished = scan !== null && scan.finished_at == null;
  const loggedIn = status.login != null;
  const busy = status.scanning || status.applying;
  const counts = { dirs: scan?.dirs_listed ?? 0, entries: scan?.entries_seen ?? 0 };
  const line = status.scanning
    ? status.last_scan?.status === "queued"
      ? t("scan.queued")
      : t("scan.running", counts)
    : scan === null
      ? t("scan.never")
      : unfinished
        ? t("scan.unfinished", counts)
        : t("scan.finished", { ...counts, time: formatTime(scan.finished_at) });
  const run = (restart: boolean) => submit.mutate({ body: { restart } });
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
            {unfinished && !busy && (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconRefresh size={16} />}
                disabled={!loggedIn}
                onClick={() => {
                  void confirm({
                    title: t("scan.restart"),
                    message: t("scan.restartConfirm"),
                    confirmLabel: t("scan.restart"),
                    danger: false,
                  }).then((ok) => {
                    if (ok) run(true);
                  });
                }}
              >
                {t("scan.restart")}
              </Button>
            )}
            <Button
              size="sm"
              leftSection={<IconPlayerPlay size={16} />}
              loading={submit.isPending || status.scanning}
              disabled={!loggedIn || status.applying}
              onClick={() => run(false)}
            >
              {scan === null ? t("scan.start") : unfinished ? t("scan.resume") : t("scan.again")}
            </Button>
          </Group>
        </Group>
        <Text size="sm" data-testid="cloud115-scan-line">
          {line}
        </Text>
        {!busy && scan?.stopped != null && scan.stopped !== "" && (
          <Text size="sm" c={toneColor("warning")}>
            {stoppedLabel(scan.stopped)}
          </Text>
        )}
        {!loggedIn && (
          <Text size="xs" c="dimmed">
            {t("scan.needLogin")}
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
