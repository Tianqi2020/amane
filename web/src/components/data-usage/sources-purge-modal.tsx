import {
  Alert,
  Badge,
  Button,
  Divider,
  Group,
  List,
  Loader,
  Modal,
  Stack,
  Table,
  Text,
} from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getDataUsageQueryKey,
  listSourcePurgesOptions,
  listSourcePurgesQueryKey,
  purgeSourcesMutation,
  restoreSourcePurgeMutation,
} from "@/client/@tanstack/react-query.gen";
import type { PurgePackage, PurgeReport, RestoreReport } from "@/client/types.gen";
import { SettingsLink } from "@/components/common/settings-link";
import { SortableTh } from "@/components/common/sortable-th";
import { PageDedupeSection } from "@/components/data-usage/page-dedupe-section";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

const STATUS_COLOR: Record<PurgePackage["status"], string> = {
  available: toneColor("success"),
  restored: toneColor("progress"),
  expired: toneColor("neutral"),
  missing: toneColor("danger"),
};

const PACKAGE_SORT_KEYS = ["time", "content", "status"] as const;
type PackageSortKey = (typeof PACKAGE_SORT_KEYS)[number];

interface SourcesPurgeModalProps {
  opened: boolean;
  onClose: () => void;
}

/**
 * 第一层历史清理: 先预览 (不改任何数据), 点确认才真清; 被清的内容先进回收包, 在下面的列表里可以还原.
 * 清理范围与保留期来自设置的「来源库」一节.
 */
export function SourcesPurgeModal({ opened, onClose }: SourcesPurgeModalProps) {
  const { t, i18n } = useTranslation("dataUsage");
  const { t: tc } = useTranslation("common");
  const [preview, setPreview] = useState<PurgeReport | null>(null);
  const [done, setDone] = useState<PurgeReport | null>(null);
  const [restored, setRestored] = useState<RestoreReport | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [deduping, setDeduping] = useState(false);

  const packages = useQuery({ ...listSourcePurgesOptions(), enabled: opened });
  // 清除记录一次取全 (弹窗里的小表): 前端排序; 「内容」按清掉的字节数排, 「状态」按显示的文字排
  const sort = useLocalSort("sources.packages", PACKAGE_SORT_KEYS);
  const accessors = useMemo<SortAccessors<PurgePackage, PackageSortKey>>(
    () => ({
      time: (entry) => entry.created_at,
      content: (entry) => entry.bytes,
      status: (entry) => t(`sourcesPurge.status.${entry.status}`),
    }),
    [t],
  );
  const purgeRows = useSortedRows(packages.data?.purges ?? [], accessors, sort.sortBy, sort.order);

  const previewMutation = useAppMutation({
    mutationOptions: purgeSourcesMutation(),
    errorMessage: (err) => {
      setError(extractErrorMessage(err, t("sourcesPurge.previewError")));
      return null;
    },
    onSuccess: (report) => {
      setError(null);
      setPreview(report);
    },
  });
  const purgeMutation = useAppMutation({
    mutationOptions: purgeSourcesMutation(),
    invalidates: [listSourcePurgesQueryKey(), getDataUsageQueryKey()],
    errorMessage: (err) => {
      // 409 (预览之后数据或设置变了) 时预览已经作废, 要重新预览
      setError(extractErrorMessage(err, t("sourcesPurge.purgeError")));
      setPreview(null);
      return null;
    },
    onSuccess: (report) => {
      setError(null);
      setPreview(null);
      setDone(report);
    },
  });
  const restoreMutation = useAppMutation({
    mutationOptions: restoreSourcePurgeMutation(),
    invalidates: [listSourcePurgesQueryKey(), getDataUsageQueryKey()],
    errorMessage: (err) => {
      setError(extractErrorMessage(err, t("sourcesPurge.restoreError")));
      return null;
    },
    onSuccess: (report) => {
      setError(null);
      setRestored(report);
    },
  });

  function startPreview() {
    setDone(null);
    setRestored(null);
    setError(null);
    previewMutation.mutate({ body: { dry_run: true } });
  }

  function reset() {
    setPreview(null);
    setDone(null);
    setRestored(null);
    setError(null);
  }

  function formatTime(value: string | null | undefined): string {
    return value ? new Date(value).toLocaleString(i18n.language) : "-";
  }

  function counts(
    entry: Pick<PurgeReport, "snapshots" | "seen" | "page_fetches" | "pages" | "resource_fetches">,
  ) {
    return t("sourcesPurge.counts", {
      snapshots: entry.snapshots,
      seen: entry.seen,
      pageFetches: entry.page_fetches,
      pages: entry.pages,
      resourceFetches: entry.resource_fetches,
    });
  }

  const busy = purgeMutation.isPending || restoreMutation.isPending || deduping;
  const canPurge =
    preview != null &&
    preview.blocked == null &&
    ((preview.snapshots ?? 0) > 0 ||
      (preview.resource_fetches ?? 0) > 0 ||
      // (fork) 可能只有「搜不到」旧搜索页的页面记录可清
      (preview.page_fetches ?? 0) > 0) &&
    !busy;

  function packageRow(entry: PurgePackage) {
    const status = entry.status;
    return (
      <Table.Tr key={entry.id} data-purge-id={entry.id}>
        <Table.Td>
          <Text size="sm">{formatTime(entry.created_at)}</Text>
          <Text size="xs" c="dimmed" ff="monospace">
            {entry.archive_path ?? "-"}
          </Text>
        </Table.Td>
        <Table.Td>
          {entry.action === "dedupe" ? (
            <Text size="xs" fw={600}>
              {t("sourcesPurge.duplicates.title")}
            </Text>
          ) : entry.scope === "miss_pages" ? (
            <Text size="xs" fw={600}>
              {t("sourcesPurge.missPagesTitle")}
            </Text>
          ) : null}
          <Text size="xs">{counts(entry)}</Text>
          <Text size="xs" c="dimmed">
            {formatFileSize(entry.bytes)}
            {entry.archive_bytes != null
              ? ` · ${t("sourcesPurge.packageSize", { size: formatFileSize(entry.archive_bytes) })}`
              : ""}
          </Text>
        </Table.Td>
        <Table.Td>
          <Badge color={STATUS_COLOR[status]} variant="light">
            {t(`sourcesPurge.status.${status}`)}
          </Badge>
          {entry.expires_at && status !== "expired" ? (
            <Text size="xs" c="dimmed">
              {t("sourcesPurge.expiresAt", { time: formatTime(entry.expires_at) })}
            </Text>
          ) : null}
          {entry.restored_at ? (
            <Text size="xs" c="dimmed">
              {t("sourcesPurge.restoredAt", { time: formatTime(entry.restored_at) })}
            </Text>
          ) : null}
        </Table.Td>
        <Table.Td ta="right">
          <Button
            size="compact-sm"
            variant="light"
            disabled={status !== "available" || busy}
            loading={
              restoreMutation.isPending && restoreMutation.variables?.path.purge_id === entry.id
            }
            onClick={() => restoreMutation.mutate({ path: { purge_id: entry.id } })}
          >
            {t("sourcesPurge.restore")}
          </Button>
        </Table.Td>
      </Table.Tr>
    );
  }

  return (
    <Modal
      opened={opened}
      onClose={busy ? () => undefined : onClose}
      onExitTransitionEnd={reset}
      title={t("sourcesPurge.title")}
      centered
      size="xl"
    >
      <Stack gap="md">
        <Text size="sm" c="dimmed">
          {t("sourcesPurge.intro")}
        </Text>

        {error ? (
          <Alert icon={<IconAlertCircle size={18} />} color={toneColor("danger")} variant="light">
            {error}
          </Alert>
        ) : null}

        <Group>
          <Button
            variant="default"
            onClick={startPreview}
            loading={previewMutation.isPending}
            disabled={busy}
          >
            {t("sourcesPurge.preview")}
          </Button>
        </Group>

        {preview ? (
          <Stack gap="xs" data-testid="sources-purge-preview">
            <Text size="sm" fw={600}>
              {t("sourcesPurge.previewTitle", {
                days: preview.retention_days,
                scope: t(`sourcesPurge.scope.${preview.scope}`),
              })}
            </Text>
            {preview.scope === "all" ? (
              <Alert
                color={toneColor("warning")}
                variant="light"
                icon={<IconAlertCircle size={18} />}
                data-testid="sources-purge-scope-all-warning"
              >
                {t("sourcesPurge.scopeAllWarning")}
              </Alert>
            ) : null}
            {preview.blocked ? (
              <Alert
                color={toneColor("warning")}
                variant="light"
                icon={<IconAlertCircle size={18} />}
              >
                {t(`sourcesPurge.blocked.${preview.blocked}`, {
                  defaultValue: t("sourcesPurge.blocked.other"),
                })}
              </Alert>
            ) : null}
            <List size="sm" spacing={2}>
              <List.Item>{counts(preview)}</List.Item>
              <List.Item>
                {t("sourcesPurge.freeSize", { size: formatFileSize(preview.bytes) })}
              </List.Item>
              {(preview.orphan_pages ?? 0) > 0 ? (
                <List.Item>
                  {t("sourcesPurge.orphanPages", { value: preview.orphan_pages })}
                </List.Item>
              ) : null}
              <List.Item>
                {t("sourcesPurge.keptInUse", {
                  rows: preview.kept_in_use,
                  hashes: preview.kept_in_use_hashes,
                })}
              </List.Item>
            </List>
            {preview.snapshots === 0 &&
            preview.resource_fetches === 0 &&
            preview.page_fetches === 0 ? (
              <Text size="sm" c="dimmed">
                {t("sourcesPurge.nothing")}
              </Text>
            ) : (
              <Text size="xs" c="dimmed">
                {t("sourcesPurge.recoverable")}
              </Text>
            )}
            <Group justify="flex-end">
              <Button
                color={toneColor("danger")}
                disabled={!canPurge}
                loading={purgeMutation.isPending}
                onClick={() =>
                  // 确认请求带上预览得到的数字与待删行 id 集合的摘要, 后端按同一个分界时刻重算, 对不上就拒绝 (409)
                  purgeMutation.mutate({
                    body: {
                      dry_run: false,
                      cutoff: preview.cutoff,
                      scope: preview.scope,
                      snapshots: preview.snapshots,
                      resource_fetches: preview.resource_fetches,
                      ids_digest: preview.ids_digest,
                      retention_days: preview.retention_days,
                    },
                  })
                }
              >
                {t("sourcesPurge.confirm")}
              </Button>
            </Group>
          </Stack>
        ) : null}

        {done ? (
          <Alert color={toneColor("success")} variant="light" title={t("sourcesPurge.doneTitle")}>
            <Text size="sm">
              {done.purge_id == null
                ? t("sourcesPurge.nothing")
                : t("sourcesPurge.done", {
                    counts: counts(done),
                    size: formatFileSize(done.bytes),
                    file: done.archive_path ?? "",
                  })}
            </Text>
            {(done.pages_leftover ?? 0) > 0 ? (
              <Text size="xs" c={toneColor("warning")}>
                {t("sourcesPurge.pagesLeftover", { value: done.pages_leftover })}
              </Text>
            ) : null}
          </Alert>
        ) : null}

        {restored ? (
          <Alert
            color={toneColor("success")}
            variant="light"
            title={t("sourcesPurge.restoredTitle")}
          >
            <Text size="sm">
              {t("sourcesPurge.restored", {
                snapshots: restored.snapshots,
                seen: restored.seen,
                pageFetches: restored.page_fetches,
                pages: restored.pages,
                resourceFetches: restored.resource_fetches,
              })}
            </Text>
            {(restored.superseded_on_restore?.length ?? 0) > 0 ? (
              <Text size="xs" c={toneColor("warning")}>
                {t("sourcesPurge.restoredSuperseded", {
                  value: restored.superseded_on_restore?.length,
                })}
              </Text>
            ) : null}
            {(restored.skipped ?? 0) > (restored.skipped_missing_snapshot ?? 0) ? (
              <Text size="xs" c={toneColor("warning")}>
                {t("sourcesPurge.restoredSkipped", {
                  value: (restored.skipped ?? 0) - (restored.skipped_missing_snapshot ?? 0),
                  detail: Object.entries(restored.skipped_ids ?? {})
                    .map(([table, ids]) => {
                      const name = t(`backups.tables.${table}`, { defaultValue: table });
                      return `${name} ${ids.join(", ")}`;
                    })
                    .join("; "),
                })}
              </Text>
            ) : null}
            {(restored.skipped_missing_snapshot ?? 0) > 0 ? (
              <Text size="xs" c={toneColor("warning")}>
                {t("sourcesPurge.restoredMissingSnapshot", {
                  value: restored.skipped_missing_snapshot,
                })}
              </Text>
            ) : null}
          </Alert>
        ) : null}

        <Divider label={t("sourcesPurge.duplicates.title")} labelPosition="left" />
        <PageDedupeSection
          disabled={busy}
          retentionDays={packages.data?.trash_retention_days}
          onBusyChange={setDeduping}
        />

        <Divider label={t("sourcesPurge.packages")} labelPosition="left" />
        {(packages.data?.unrecorded_packages?.length ?? 0) > 0 ? (
          <Alert color={toneColor("warning")} variant="light" icon={<IconAlertCircle size={18} />}>
            {t("sourcesPurge.unrecordedPackages", {
              value: packages.data?.unrecorded_packages?.length,
              names: packages.data?.unrecorded_packages?.join(", "),
            })}
          </Alert>
        ) : null}
        {packages.isLoading ? (
          <Group justify="center">
            <Loader size="sm" />
          </Group>
        ) : packages.error ? (
          <Text size="sm" c={toneColor("danger")}>
            {extractErrorMessage(packages.error, t("sourcesPurge.listError"))}
          </Text>
        ) : (packages.data?.purges.length ?? 0) === 0 ? (
          <Text size="sm" c="dimmed">
            {t("sourcesPurge.noPackages")}
          </Text>
        ) : (
          <>
            <Group gap="xs" wrap="nowrap">
              <Text size="xs" c="dimmed">
                {packages.data?.trash_retention_days
                  ? t("sourcesPurge.retention", { days: packages.data.trash_retention_days })
                  : t("sourcesPurge.retentionNever")}
              </Text>
              {/* (fork) 回收包保留期在设置的「旧文件与回收站」页 */}
              <SettingsLink
                variant="text"
                section="cleanup"
                label={tc("settingsLink.trashSettings")}
              />
            </Group>
            <Table.ScrollContainer minWidth={640}>
              <Table verticalSpacing="xs">
                <Table.Thead>
                  <Table.Tr>
                    <SortableTh field="time" label={t("sourcesPurge.columns.time")} {...sort} />
                    <SortableTh
                      field="content"
                      label={t("sourcesPurge.columns.content")}
                      {...sort}
                    />
                    <SortableTh field="status" label={t("sourcesPurge.columns.status")} {...sort} />
                    <Table.Th />
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>{purgeRows.map(packageRow)}</Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          </>
        )}
      </Stack>
    </Modal>
  );
}
