import { Alert, Button, Code, Group, List, Stack, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getDataUsageQueryKey,
  listSourcePurgesQueryKey,
  previewDuplicatePagesMutation,
  removeDuplicatePagesMutation,
} from "@/client/@tanstack/react-query.gen";
import type { PageDedupeReport } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

/** 重复页面记录: 先预览, 确认后才删; 删掉的行进回收包, 和保留期清理共用下面的回收包列表. */
export function PageDedupeSection({
  disabled,
  retentionDays,
  onBusyChange,
}: {
  disabled: boolean;
  /** 回收包保留天数, 0 为不按时间到期; 还没读到时不传. */
  retentionDays: number | undefined;
  /** 删除进行中为 true: 弹窗据此锁住 (不能关、不能同时清理或还原). */
  onBusyChange: (busy: boolean) => void;
}) {
  const { t } = useTranslation("dataUsage");
  const [preview, setPreview] = useState<PageDedupeReport | null>(null);
  const [done, setDone] = useState<PageDedupeReport | null>(null);
  const [error, setError] = useState<string | null>(null);

  const previewMutation = useAppMutation({
    mutationOptions: previewDuplicatePagesMutation(),
    errorMessage: (err) => {
      setError(extractErrorMessage(err, t("sourcesPurge.previewError")));
      return null;
    },
    onSuccess: (report) => {
      setError(null);
      setPreview(report);
    },
  });
  const removeMutation = useAppMutation({
    mutationOptions: removeDuplicatePagesMutation(),
    invalidates: [listSourcePurgesQueryKey(), getDataUsageQueryKey()],
    errorMessage: (err) => {
      // 预览之后数据变了时预览已经作废, 要重新预览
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

  return (
    <Stack gap="xs">
      <Text size="sm" c="dimmed">
        {t("sourcesPurge.duplicates.intro")}
      </Text>
      {error ? (
        <Alert icon={<IconAlertCircle size={18} />} color={toneColor("danger")} variant="light">
          {error}
        </Alert>
      ) : null}
      <Group>
        <Button
          variant="default"
          loading={previewMutation.isPending}
          disabled={disabled || removeMutation.isPending}
          onClick={() => {
            setDone(null);
            setError(null);
            previewMutation.mutate({});
          }}
        >
          {t("sourcesPurge.duplicates.preview")}
        </Button>
      </Group>
      {preview ? (
        <Stack gap="xs" data-testid="page-dedupe-preview">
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
          <Text size="sm">
            {preview.page_fetches
              ? t("sourcesPurge.duplicates.found", {
                  rows: preview.page_fetches,
                  snapshots: preview.snapshots,
                })
              : t("sourcesPurge.nothing")}
          </Text>
          {preview.samples?.length ? (
            <List size="xs" spacing={2}>
              {preview.samples.map((sample) => (
                <List.Item key={sample.id}>
                  #{sample.id} {sample.site_key} {sample.subject_key} <Code>{sample.url}</Code>
                </List.Item>
              ))}
            </List>
          ) : null}
          {preview.page_fetches ? (
            <>
              <Text size="xs" c="dimmed">
                {t("sourcesPurge.duplicates.recovery")}
                {retentionDays === undefined
                  ? null
                  : ` ${
                      retentionDays
                        ? t("sourcesPurge.duplicates.keptDays", { days: retentionDays })
                        : t("sourcesPurge.retentionNever")
                    }`}
              </Text>
              <Group justify="flex-end">
                <Button
                  color={toneColor("danger")}
                  disabled={disabled || preview.blocked != null}
                  loading={removeMutation.isPending}
                  onClick={() => {
                    onBusyChange(true);
                    removeMutation.mutate(
                      {
                        body: {
                          page_fetches: preview.page_fetches ?? 0,
                          ids_digest: preview.ids_digest,
                        },
                      },
                      { onSettled: () => onBusyChange(false) },
                    );
                  }}
                >
                  {t("sourcesPurge.duplicates.confirm")}
                </Button>
              </Group>
            </>
          ) : null}
        </Stack>
      ) : null}
      {done ? (
        <Alert color={toneColor("success")} variant="light" title={t("sourcesPurge.doneTitle")}>
          <Text size="sm">
            {done.purge_id == null
              ? t("sourcesPurge.nothing")
              : t("sourcesPurge.duplicates.done", {
                  rows: done.page_fetches,
                  file: done.archive_path ?? "",
                })}
          </Text>
        </Alert>
      ) : null}
    </Stack>
  );
}
