import {
  Alert,
  Anchor,
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Paper,
  SimpleGrid,
  Stack,
  Text,
  Tooltip,
} from "@mantine/core";
import { IconAlertCircle, IconFolders, IconRefresh, IconTrash } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  checkSourcePagesMutation,
  clearDataUsageItemsMutation,
  databaseBackupCleanupStatusQueryKey,
  getDataUsageQueryKey,
  listDatabaseBackupsQueryKey,
  lineageBackfillMutation,
} from "@/client/@tanstack/react-query.gen";
import type { DataClearResult, DataUsageItem, DataUsagePart } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { BackupRunStatus, DailyBackupStatus } from "@/components/data-usage/backup-details"; // (fork)
import { ClearConfirmModal } from "@/components/data-usage/clear-confirm-modal";
import { OnlineBackfillCard } from "@/components/data-usage/online-backfill-card"; // (fork)
import { OrphanCleanupCard } from "@/components/data-usage/orphan-cleanup-card";
import { SourcesPurgeModal } from "@/components/data-usage/sources-purge-modal";
import { UsageTable } from "@/components/data-usage/usage-table";
import { useDiscardDataPack } from "@/components/metadata/discard-data-pack-card"; // (fork)
import { useDiscardMovieNfo } from "@/components/metadata/discard-movie-nfo-card"; // (fork)
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useLibraryDataUsage, useLocalDataUsage } from "@/hooks/use-data-usage";
import { useUsageLabels } from "@/hooks/use-usage-labels";
import { extractErrorMessage } from "@/lib/api-error";
import {
  groupByLocation,
  groupByType,
  isSelectable,
  partsOfLocation,
  sumBytes,
  type UsageGroup,
  type UsageView,
  withLibraryResults,
} from "@/lib/data-usage";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { useLocalEnumPref } from "@/lib/ui-prefs";

const VIEWS = ["location", "type"] as const satisfies readonly UsageView[];

const RESULT_COLOR = {
  cleared: toneColor("success"),
  partial: toneColor("warning"),
  failed: toneColor("danger"),
  nothing: toneColor("neutral"),
  started: toneColor("progress"), // (fork)
} as const satisfies Record<DataClearResult["status"], string>;

/** 数据管理: 总览 + 按位置 / 按类型的分组表 + 勾选清除. 媒体库在 NAS 上, 默认不扫, 点按钮才统计. */
export function DataUsagePanel() {
  const { t, i18n } = useTranslation("dataUsage");
  const labels = useUsageLabels();
  const queryClient = useQueryClient();
  const [view, setView] = useLocalEnumPref("data.usage.view", VIEWS, "location");
  // 本次打开软件期间统计过媒体库的, 回到页面直接显示上次结果.
  const [withLibraries, setWithLibraries] = useState(() => {
    const key = getDataUsageQueryKey({ query: { include_libraries: true } });
    return queryClient.getQueryData(key) != null;
  });
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  // (fork) 打开确认框时看到的条目: 之后数据刷新也按这一份清.
  const [confirming, setConfirming] = useState<DataUsageItem[]>([]);
  const [results, setResults] = useState<DataClearResult[] | null>(null);
  const [purgingSources, setPurgingSources] = useState(false);

  const local = useLocalDataUsage();
  const full = useLibraryDataUsage(withLibraries);
  // 带媒体库的结果是本地结果的超集, 取到后以它为准; 等待期间继续显示本地结果.
  // 回到页面时只重统计本地目录, 这时目录部分用新的, 媒体库部分沿用上次的.
  // (fork) 本地各块都比它新才换, 免得拿还没更新的块盖掉它.
  const librariesOlder =
    full.data != null && local.complete && local.oldestUpdatedAt > full.dataUpdatedAt;
  // (fork) 带媒体库的结果本身是完整的, 有了它就不用再等本地各块.
  const pending = full.data == null ? local.pending : [];
  const failed = full.data == null ? local.failed : [];
  const data = useMemo(
    () =>
      librariesOlder && local.data != null && full.data != null
        ? withLibraryResults(local.data, full.data)
        : (full.data ?? local.data),
    [librariesOlder, local.data, full.data],
  );
  const scannedAt = librariesOlder || full.data == null ? local.dataUpdatedAt : full.dataUpdatedAt;
  const rescanning = local.isRefetching || (full.isFetching && full.data != null);
  const formatTime = (at: number) => new Date(at).toLocaleString(i18n.language);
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
    // (fork) 备份明细与后台清理状态
    invalidates: [listDatabaseBackupsQueryKey(), databaseBackupCleanupStatusQueryKey()],
    // (fork) 只是交给后台: 用蓝色.
    toastKind: (response) =>
      response.results.every((r) => r.status === "started") ? "submitted" : "success",
    successToast: (response) =>
      response.results.every((r) => r.status === "started")
        ? t("result.status.started")
        : t("result.freedToast", { size: formatFileSize(response.freed_bytes) }),
    onSuccess: (response) => {
      // (fork) 先取消再失效: 还没出过结果的统计 (如首次统计媒体库) 只失效不会重发, 清除前的数会晚到.
      const queryKey = getDataUsageQueryKey();
      void queryClient
        .cancelQueries({ queryKey })
        .then(() => queryClient.invalidateQueries({ queryKey }));
      setResults(response.results);
      setSelected(new Set());
      setConfirming([]);
    },
  });

  // 来源库 / 第二层维护: 都是后台任务, 提交后在任务页看结果
  const pagesCheckMutation = useAppMutation({
    mutationOptions: checkSourcePagesMutation(),
    successToast: t("maintenance.submitted"),
    toastKind: "submitted",
  });
  const lineageBackfillTask = useAppMutation({
    mutationOptions: lineageBackfillMutation(),
    successToast: t("maintenance.submitted"),
    toastKind: "submitted",
  });

  const discardNfo = useDiscardMovieNfo(); // (fork)
  const discardPack = useDiscardDataPack(); // (fork) 存量弃置片补写数据包与缓存包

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
    void queryClient.invalidateQueries({ queryKey: listDatabaseBackupsQueryKey() }); // (fork)
  }

  /** (fork) 分块的名称, 用在「正在统计」「未统计到」里. */
  function partNames(parts: readonly DataUsagePart[]): string {
    const names: Record<DataUsagePart, string> = {
      small: t("parts.small"),
      series_catalog: labels.typeName("series_catalog_cache"),
      resources: t("parts.resources"),
      task_logs: labels.typeName("task_logs"),
    };
    return parts.map((part) => names[part]).join(t("pendingSeparator"));
  }

  function resultName(result: DataClearResult): string {
    const item = items.find((candidate) => candidate.key === result.key);
    return item ? `${labels.typeName(item.type)} · ${labels.locationName(item)}` : result.key;
  }

  return (
    <Stack gap="lg" w="100%">
      <TabToolbar
        start={
          <Text size="sm" c="dimmed">
            {t("subtitle")}
          </Text>
        }
        end={
          <>
            {withLibraries ? null : (
              <Tooltip label={t("librariesHint")} multiline maw={320}>
                <Button
                  size="sm"
                  variant="default"
                  leftSection={<IconFolders size={16} />}
                  onClick={() => setWithLibraries(true)}
                >
                  {t("includeLibraries")}
                </Button>
              </Tooltip>
            )}
            <HintedActionIcon
              label={t("refresh")}
              variant="default"
              size={36}
              loading={refreshing}
              onClick={refresh}
            >
              <IconRefresh size={18} />
            </HintedActionIcon>
          </>
        }
      />

      <Text size="xs" c="dimmed" data-testid="data-moved-note">
        {t("moved.prefix")}{" "}
        <Link to="/nfo-reviews" search={{ tab: "outputs" }}>
          {t("moved.outputs")}
        </Link>
        {" · "}
        <Link to="/nfo-reviews" search={{ tab: "placeholders" }}>
          {t("moved.placeholders")}
        </Link>
      </Text>

      <Group gap="xs" data-testid="sources-maintenance">
        <Tooltip label={t("maintenance.pagesCheckHint")} multiline maw={320}>
          <Button
            size="xs"
            variant="default"
            loading={pagesCheckMutation.isPending}
            disabled={runningTasks > 0}
            onClick={() => pagesCheckMutation.mutate({})}
          >
            {t("maintenance.pagesCheck")}
          </Button>
        </Tooltip>
        <Tooltip label={t("maintenance.lineageBackfillHint")} multiline maw={320}>
          <Button
            size="xs"
            variant="default"
            loading={lineageBackfillTask.isPending}
            disabled={runningTasks > 0}
            onClick={() => lineageBackfillTask.mutate({})}
          >
            {t("maintenance.lineageBackfill")}
          </Button>
        </Tooltip>
        <Button
          size="xs"
          variant="default"
          loading={discardNfo.pending}
          onClick={() => void discardNfo.start()}
        >
          {discardNfo.label}
        </Button>
        <Button
          size="xs"
          variant="default"
          loading={discardPack.pending}
          onClick={() => void discardPack.start()}
        >
          {discardPack.label}
        </Button>
      </Group>
      {discardNfo.dialog}

      <OrphanCleanupCard busy={runningTasks > 0} />
      <OnlineBackfillCard />

      {error ? (
        <Alert icon={<IconAlertCircle size={18} />} color={toneColor("danger")} variant="light">
          {extractErrorMessage(error, t("loadError"))}
        </Alert>
      ) : null}

      {results ? (
        <Alert
          color={toneColor("progress")}
          variant="light"
          withCloseButton
          closeButtonLabel={t("result.dismiss")}
          onClose={() => setResults(null)}
          title={t("result.title")}
        >
          <Stack gap={4}>
            {/* (fork) 全部还在后台核对时没有释放量可报 */}
            {results.every((r) => r.status === "started") ? null : (
              <Text size="sm" fw={600}>
                {t("result.freed", {
                  size: formatFileSize(results.reduce((sum, r) => sum + (r.freed_bytes ?? 0), 0)),
                })}
              </Text>
            )}
            {results.map((result) => (
              <Group key={result.key} gap="xs" align="flex-start" wrap="nowrap">
                <Badge color={RESULT_COLOR[result.status]} variant="light">
                  {t(`result.status.${result.status}`)}
                </Badge>
                <Stack gap={0}>
                  <Text size="sm">
                    {resultName(result)}
                    {result.status === "nothing" || result.status === "started"
                      ? ""
                      : ` · ${t("result.entry", { size: formatFileSize(result.freed_bytes ?? 0) })}`}
                  </Text>
                  {result.moved_to_undo === true ? (
                    <Text size="xs" c="dimmed">
                      {t("result.movedToUndo")}
                    </Text>
                  ) : null}
                  {result.error ? (
                    <Text size="xs" c={toneColor("danger")}>
                      {result.error}
                    </Text>
                  ) : null}
                </Stack>
              </Group>
            ))}
          </Stack>
        </Alert>
      ) : null}

      <BackupRunStatus />
      <DailyBackupStatus />

      {data == null ? (
        pending.length === 0 ? null : (
          <Center py="xl">
            <Stack align="center" gap="xs">
              <Loader size="sm" />
              <Text size="sm" c="dimmed" ta="center">
                {t("scanning")}
              </Text>
            </Stack>
          </Center>
        )
      ) : (
        <>
          <Group gap="xs" data-testid="usage-scanned-at">
            {rescanning ? <Loader size="xs" /> : null}
            <Text size="xs" c="dimmed">
              {[
                t("scannedAt", { time: formatTime(scannedAt) }),
                librariesOlder
                  ? t("librariesScannedAt", { time: formatTime(full.dataUpdatedAt) })
                  : null,
                rescanning && local.previousAt == null ? t("rescanning") : null,
                full.data == null && local.previousAt != null
                  ? t("previousResources", { time: formatTime(Date.parse(local.previousAt)) })
                  : null,
              ]
                .filter((part) => part != null)
                .join(" · ")}
            </Text>
          </Group>

          <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }} spacing="sm">
            {data.locations.map((where) => (
              <Paper key={where.location} withBorder p="md" data-location={where.location}>
                <Stack gap={4}>
                  <Text size="sm" c="dimmed">
                    {labels.locationName({ location: where.location, location_label: where.label })}
                  </Text>
                  <Group gap="xs" align="baseline">
                    <Text fz={26} fw={700} lh={1.1}>
                      {formatFileSize(where.total_bytes)}
                    </Text>
                    {partsOfLocation(where.location).some((part) => pending.includes(part)) ? (
                      <Text size="xs" c="dimmed">
                        {t("overview.counting")}
                      </Text>
                    ) : null}
                    {partsOfLocation(where.location).some((part) => failed.includes(part)) ? (
                      <Text size="xs" c={toneColor("danger")}>
                        {t("overview.scanError")}
                      </Text>
                    ) : null}
                  </Group>
                  <Text size="xs" c="dimmed" ff="monospace" truncate="end">
                    {where.path}
                  </Text>
                  <Text size="xs" c="dimmed">
                    {where.free_bytes == null
                      ? t("overview.freeUnknown")
                      : t("overview.free", { size: formatFileSize(where.free_bytes) })}
                  </Text>
                  {where.error ? (
                    <Text size="xs" c={toneColor("danger")}>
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
              color={toneColor("warning")}
              variant="light"
              title={t("busy.title", { value: runningTasks })}
            >
              <Text size="sm">{t("busy.body")}</Text>
              <Anchor component={Link} to="/tasks" size="sm">
                {t("busy.goTasks")}
              </Anchor>
            </Alert>
          ) : null}

          <EnumToggle
            options={VIEWS}
            value={view}
            getLabel={(v) => (v === "type" ? t("view.byType") : t("view.byLocation"))}
            onChange={setView}
          />

          {items.length === 0 ? (
            pending.length === 0 && failed.length === 0 ? (
              <EmptyState message={t("empty")} />
            ) : null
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

          {pending.length > 0 ? (
            <Group gap="xs" data-testid="usage-pending">
              <Loader size="xs" />
              <Text size="sm" c="dimmed">
                {t("pending", { names: partNames(pending) })}
              </Text>
            </Group>
          ) : null}
          {failed.length > 0 ? (
            <Text size="sm" c={toneColor("danger")} data-testid="usage-failed">
              {t("failedParts", { names: partNames(failed) })}
            </Text>
          ) : null}

          <Paper
            withBorder
            p="sm"
            style={{ position: "sticky", bottom: 0, zIndex: 5 }}
            data-testid="selection-bar"
          >
            <Group justify="space-between" wrap="wrap" gap="xs">
              <Text size="sm">
                {chosen.length === 0
                  ? t("selection.empty")
                  : t("selection.summary", {
                      value: chosen.length,
                      size: formatFileSize(sumBytes(chosen)),
                    })}
              </Text>
              <Button
                color={toneColor("danger")}
                size="sm"
                leftSection={<IconTrash size={16} />}
                disabled={chosen.length === 0}
                onClick={() => setConfirming(chosen)}
              >
                {t("selection.clear")}
              </Button>
            </Group>
          </Paper>

          <SourcesPurgeModal opened={purgingSources} onClose={() => setPurgingSources(false)} />

          <ClearConfirmModal
            items={confirming}
            pending={clearMutation.isPending}
            onCancel={() => setConfirming([])}
            onConfirm={(confirmLossy) =>
              clearMutation.mutate({
                // 直接传确认框里勾选框的状态.
                body: {
                  keys: confirming.map((i) => i.key),
                  confirm_lossy: confirmLossy,
                  // (fork) 库回收目录与撤销记录: 只清看到过的.
                  snapshots: Object.fromEntries(
                    confirming.flatMap((i) => (i.snapshot ? [[i.key, i.snapshot]] : [])),
                  ),
                },
              })
            }
          />
        </>
      )}
    </Stack>
  );
}
