import {
  ActionIcon,
  Alert,
  Anchor,
  Badge,
  Button,
  Group,
  Loader,
  Paper,
  SegmentedControl,
  SimpleGrid,
  Stack,
  Text,
  Title,
  Tooltip,
} from "@mantine/core";
import { IconAlertCircle, IconFolders, IconRefresh, IconTrash } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  clearDataUsageItemsMutation,
  getDataUsageQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { DataClearResult } from "@/client/types.gen";
import { ClearConfirmModal } from "@/components/data-usage/clear-confirm-modal";
import { OutputsCard } from "@/components/data-usage/outputs-card";
import { SourcesPurgeModal } from "@/components/data-usage/sources-purge-modal";
import { PlaceholderReviewCard } from "@/components/data-usage/placeholder-review-card";
import { UsageTable } from "@/components/data-usage/usage-table";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useDataUsage } from "@/hooks/use-data-usage";
import { useUsageLabels } from "@/hooks/use-usage-labels";
import { extractErrorMessage } from "@/lib/api-error";
import {
  groupByLocation,
  groupByType,
  isSelectable,
  sumBytes,
  type UsageGroup,
  type UsageView,
} from "@/lib/data-usage";
import { formatFileSize } from "@/lib/utils";

const RESULT_COLOR = {
  cleared: "green",
  partial: "yellow",
  failed: "red",
  nothing: "gray",
} as const satisfies Record<DataClearResult["status"], string>;

/** 数据管理: 总览 + 按位置 / 按类型的分组表 + 勾选清除. 媒体库在 NAS 上, 默认不扫, 点按钮才统计. */
export function DataUsagePanel() {
  const { t } = useTranslation("dataUsage");
  const labels = useUsageLabels();
  const queryClient = useQueryClient();
  const [view, setView] = useState<UsageView>("location");
  const [withLibraries, setWithLibraries] = useState(false);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const [results, setResults] = useState<DataClearResult[] | null>(null);
  const [purgingSources, setPurgingSources] = useState(false);

  const local = useDataUsage(false, true);
  const full = useDataUsage(true, withLibraries);
  // 带媒体库的结果是本地结果的超集, 取到后以它为准; 等待期间继续显示本地结果.
  const data = full.data ?? local.data;
  const error = local.error ?? full.error;
  const refreshing = local.isFetching || full.isFetching;

  const runningTasks = data?.running_tasks ?? 0;
  const items = useMemo(() => data?.items ?? [], [data]);
  const groups = useMemo(
    () =>
      data == null
        ? []
        : view === "location"
          ? groupByLocation(items, data.locations)
          : groupByType(items),
    [data, items, view],
  );
  // 数据刷新后不再可选的项 (被清掉、有任务开始运行) 自动从选择里剔除.
  const chosen = useMemo(
    () => items.filter((item) => selected.has(item.key) && isSelectable(item, runningTasks)),
    [items, selected, runningTasks],
  );

  const clearMutation = useAppMutation({
    mutationOptions: clearDataUsageItemsMutation(),
    invalidates: [getDataUsageQueryKey()],
    successToast: (response) =>
      t("result.freedToast", { size: formatFileSize(response.freed_bytes) }),
    onSuccess: (response) => {
      setResults(response.results);
      setSelected(new Set());
      setConfirming(false);
    },
  });

  function toggleItem(key: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleGroup(group: UsageGroup, checked: boolean) {
    setSelected((prev) => {
      const next = new Set(prev);
      for (const item of group.items) {
        if (!isSelectable(item, runningTasks)) continue;
        if (checked) next.add(item.key);
        else next.delete(item.key);
      }
      return next;
    });
  }

  function refresh() {
    void queryClient.invalidateQueries({ queryKey: getDataUsageQueryKey() });
  }

  function resultName(result: DataClearResult): string {
    const item = items.find((candidate) => candidate.key === result.key);
    return item ? `${labels.typeName(item.type)} · ${labels.locationName(item)}` : result.key;
  }

  return (
    <Stack gap="lg" maw={1280} mx="auto" w="100%">
      <Group justify="space-between" align="flex-start" wrap="nowrap">
        <Stack gap={4}>
          <Title order={2}>{t("title")}</Title>
          <Text size="sm" c="dimmed">
            {t("subtitle")}
          </Text>
        </Stack>
        <Group gap="xs" wrap="nowrap">
          {withLibraries ? null : (
            <Tooltip label={t("librariesHint")} multiline maw={320}>
              <Button
                variant="light"
                leftSection={<IconFolders size={16} />}
                onClick={() => setWithLibraries(true)}
              >
                {t("includeLibraries")}
              </Button>
            </Tooltip>
          )}
          <Tooltip label={t("refresh")}>
            <ActionIcon
              variant="default"
              size="lg"
              aria-label={t("refresh")}
              loading={refreshing}
              onClick={refresh}
            >
              <IconRefresh size={18} />
            </ActionIcon>
          </Tooltip>
        </Group>
      </Group>

      <PlaceholderReviewCard />
      <OutputsCard />

      {error ? (
        <Alert icon={<IconAlertCircle size={18} />} color="red" variant="light">
          {extractErrorMessage(error, t("loadError"))}
        </Alert>
      ) : null}

      {results ? (
        <Alert
          color="blue"
          variant="light"
          withCloseButton
          closeButtonLabel={t("result.dismiss")}
          onClose={() => setResults(null)}
          title={t("result.title")}
        >
          <Stack gap={4}>
            <Text size="sm" fw={600}>
              {t("result.freed", {
                size: formatFileSize(results.reduce((sum, r) => sum + (r.freed_bytes ?? 0), 0)),
              })}
            </Text>
            {results.map((result) => (
              <Group key={result.key} gap="xs" align="flex-start" wrap="nowrap">
                <Badge color={RESULT_COLOR[result.status]} variant="light">
                  {t(`result.status.${result.status}`)}
                </Badge>
                <Stack gap={0}>
                  <Text size="sm">
                    {resultName(result)}
                    {result.status === "nothing"
                      ? ""
                      : ` · ${t("result.entry", { size: formatFileSize(result.freed_bytes ?? 0) })}`}
                  </Text>
                  {result.moved_to_undo === true ? (
                    <Text size="xs" c="dimmed">
                      {t("result.movedToUndo")}
                    </Text>
                  ) : null}
                  {result.error ? (
                    <Text size="xs" c="red">
                      {result.error}
                    </Text>
                  ) : null}
                </Stack>
              </Group>
            ))}
          </Stack>
        </Alert>
      ) : null}

      {data == null ? (
        error ? null : (
          <Group justify="center" py="xl">
            <Loader size="sm" />
          </Group>
        )
      ) : (
        <>
          <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="sm">
            {data.locations.map((where) => (
              <Paper key={where.location} withBorder p="md" data-location={where.location}>
                <Stack gap={4}>
                  <Text size="sm" c="dimmed">
                    {labels.locationName({ location: where.location, location_label: where.label })}
                  </Text>
                  <Text fz={26} fw={700} lh={1.1}>
                    {formatFileSize(where.total_bytes)}
                  </Text>
                  <Text size="xs" c="dimmed" ff="monospace" truncate="end">
                    {where.path}
                  </Text>
                  <Text size="xs" c="dimmed">
                    {where.free_bytes == null
                      ? t("overview.freeUnknown")
                      : t("overview.free", { size: formatFileSize(where.free_bytes) })}
                  </Text>
                  {where.error ? (
                    <Text size="xs" c="red">
                      {t("overview.scanError")}: {where.error}
                    </Text>
                  ) : null}
                </Stack>
              </Paper>
            ))}
          </SimpleGrid>

          {full.isFetching && withLibraries && full.data == null ? (
            <Group gap="xs">
              <Loader size="xs" />
              <Text size="sm" c="dimmed">
                {t("librariesHint")}
              </Text>
            </Group>
          ) : null}

          {runningTasks > 0 ? (
            <Alert
              icon={<IconAlertCircle size={18} />}
              color="yellow"
              variant="light"
              title={t("busy.title", { value: runningTasks })}
            >
              <Text size="sm">{t("busy.body")}</Text>
              <Anchor component={Link} to="/tasks" size="sm">
                {t("busy.goTasks")}
              </Anchor>
            </Alert>
          ) : null}

          <SegmentedControl
            w="fit-content"
            value={view}
            onChange={(next) => setView(next === "type" ? "type" : "location")}
            data={[
              { value: "location", label: t("view.byLocation") },
              { value: "type", label: t("view.byType") },
            ]}
          />

          {items.length === 0 ? (
            <Text c="dimmed">{t("empty")}</Text>
          ) : (
            <UsageTable
              groups={groups}
              view={view}
              selected={selected}
              runningTasks={runningTasks}
              onToggleItem={toggleItem}
              onToggleGroup={toggleGroup}
              onOpenSourcesPurge={() => setPurgingSources(true)}
            />
          )}

          <Paper
            withBorder
            p="sm"
            style={{ position: "sticky", bottom: 0, zIndex: 5 }}
            data-testid="selection-bar"
          >
            <Group justify="space-between">
              <Text size="sm">
                {chosen.length === 0
                  ? t("selection.empty")
                  : t("selection.summary", {
                      value: chosen.length,
                      size: formatFileSize(sumBytes(chosen)),
                    })}
              </Text>
              <Button
                color="red"
                leftSection={<IconTrash size={16} />}
                disabled={chosen.length === 0}
                onClick={() => setConfirming(true)}
              >
                {t("selection.clear")}
              </Button>
            </Group>
          </Paper>

          <SourcesPurgeModal opened={purgingSources} onClose={() => setPurgingSources(false)} />

          <ClearConfirmModal
            items={confirming ? chosen : []}
            pending={clearMutation.isPending}
            onCancel={() => setConfirming(false)}
            onConfirm={() => clearMutation.mutate({ body: { keys: chosen.map((i) => i.key) } })}
          />
        </>
      )}
    </Stack>
  );
}
