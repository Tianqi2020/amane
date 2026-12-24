// (fork) 清除空条目: 没有任何影片关联的系列 / 演员 / 导演 / 片商 / 发行商 (厂牌) / 标签. 先预演列出, 再由用户确认删除.
import {
  Alert,
  Badge,
  Button,
  Checkbox,
  Group,
  Paper,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cleanupOrphansMutation,
  listOrphanArchiveOptions,
  listOrphanArchiveQueryKey,
  restoreOrphanMutation,
} from "@/client/@tanstack/react-query.gen";
import type { FacetKind, OrphanCleanupResponse } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { toneColor } from "@/lib/ui-colors";

/** 接口支持清理的种类 (不含用户自建的标签). */
export const ORPHAN_KINDS = [
  "series",
  "actor",
  "director",
  "studio",
  "publisher",
  "tag",
] as const satisfies readonly FacetKind[];
type OrphanKind = (typeof ORPHAN_KINDS)[number];

const PROTECT_REASONS = [
  "favorite",
  "facet_rule",
  "facet_dedup_review",
  "user_tag",
  "locked_fields",
  "aliases",
  "actor_push",
  "person_data",
  "series_catalog",
  "performer_flag",
  "trusted_site",
  "pending_costar",
  "manual_id",
  "restored",
] as const;

/** 最近清掉的条目 (含程序自动清的), 可按条放回. */
function ArchivedList() {
  const { t } = useTranslation("dataUsage");
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const archived = useQuery({ ...listOrphanArchiveOptions(), enabled: open });
  const restore = useMutation({
    ...restoreOrphanMutation(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: listOrphanArchiveQueryKey() }),
  });
  return (
    <Stack gap="xs">
      <Group>
        <Button size="xs" variant="subtle" onClick={() => setOpen(!open)}>
          {t("orphans.archived")}
        </Button>
      </Group>
      {restore.error != null ? (
        <Alert color={toneColor("danger")} variant="light">
          {extractErrorMessage(restore.error, t("orphans.restoreFailed"))}
        </Alert>
      ) : null}
      {restore.data != null && restore.data.missing > 0 ? (
        <Alert color={toneColor("warning")} variant="light">
          {t("orphans.restoredMissing", { value: restore.data.missing })}
        </Alert>
      ) : null}
      {open && archived.data?.length === 0 ? (
        <Text size="xs" c="dimmed">
          {t("orphans.archivedNone")}
        </Text>
      ) : null}
      {open
        ? archived.data?.map((item) => (
            <Group key={`${item.file}:${item.kind}:${item.id}`} gap="xs">
              <Text size="xs">
                {t(`orphans.kinds.${item.kind as OrphanKind}`)} {item.name}
              </Text>
              <Button
                size="compact-xs"
                variant="default"
                loading={restore.isPending}
                onClick={() => restore.mutate({ body: item })}
              >
                {t("orphans.restore")}
              </Button>
            </Group>
          ))
        : null}
    </Stack>
  );
}

export function OrphanCleanupCard({ busy }: { busy: boolean }) {
  const { t } = useTranslation("dataUsage");
  const [kinds, setKinds] = useState<ReadonlySet<OrphanKind>>(new Set(ORPHAN_KINDS));
  const [report, setReport] = useState<OrphanCleanupResponse | null>(null);
  const chosen = ORPHAN_KINDS.filter((k) => kinds.has(k));

  const scan = useMutation({
    ...cleanupOrphansMutation(),
    onSuccess: (data) => setReport(data),
  });
  const remove = useMutation({
    ...cleanupOrphansMutation(),
    onSuccess: (data) => setReport(data),
  });

  const found = report?.dry_run ? report.kinds.reduce((sum, k) => sum + k.total, 0) : 0;

  async function onDelete() {
    if (report == null || !report.dry_run) return;
    const lines = report.kinds
      .filter((k) => k.total > 0)
      .map((k) => `${t(`orphans.kinds.${k.kind as OrphanKind}`)} ${k.total}`)
      .join("、");
    const ok = await confirm({
      title: t("orphans.confirmTitle"),
      message: t("orphans.confirmBody", { total: found, lines }),
      confirmLabel: t("orphans.delete"),
    });
    if (ok) remove.mutate({ body: { dry_run: false, kinds: chosen } });
  }

  const error = scan.error ?? remove.error;
  return (
    <Paper withBorder p="md" data-testid="orphan-cleanup">
      <Stack gap="xs">
        <Title order={4}>{t("orphans.title")}</Title>
        <Text size="sm" c="dimmed">
          {t("orphans.hint")}
        </Text>
        <Group gap="md">
          {ORPHAN_KINDS.map((kind) => (
            <Checkbox
              key={kind}
              size="xs"
              label={t(`orphans.kinds.${kind}`)}
              checked={kinds.has(kind)}
              onChange={(e) => {
                const next = new Set(kinds);
                if (e.currentTarget.checked) next.add(kind);
                else next.delete(kind);
                setKinds(next);
                setReport(null);
              }}
            />
          ))}
        </Group>
        <Group gap="xs">
          <Button
            size="xs"
            variant="default"
            loading={scan.isPending}
            disabled={chosen.length === 0}
            onClick={() => scan.mutate({ body: { dry_run: true, kinds: chosen } })}
          >
            {t("orphans.preview")}
          </Button>
          <Button
            size="xs"
            color={toneColor("danger")}
            loading={remove.isPending}
            disabled={!report?.dry_run || found === 0 || busy}
            onClick={() => void onDelete()}
          >
            {t("orphans.delete")}
          </Button>
          {busy ? (
            <Text size="xs" c="dimmed">
              {t("orphans.busy")}
            </Text>
          ) : null}
        </Group>
        {error != null ? (
          <Alert color={toneColor("danger")} variant="light">
            {extractErrorMessage(error, t("orphans.failed"))}
          </Alert>
        ) : null}
        {report != null ? (
          <Stack gap="xs" data-testid="orphan-report">
            {!report.dry_run ? (
              <Alert color={toneColor("progress")} variant="light">
                {t("orphans.done", { total: report.deleted_total ?? 0 })}
                {report.archive != null ? ` ${t("orphans.archive", { path: report.archive })}` : ""}
                {report.backup != null ? ` ${t("orphans.backup", { path: report.backup })}` : ""}
              </Alert>
            ) : null}
            <Table withRowBorders={false} fz="xs">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("orphans.columns.kind")}</Table.Th>
                  <Table.Th>
                    {report.dry_run
                      ? t("orphans.columns.willDelete")
                      : t("orphans.columns.deleted")}
                  </Table.Th>
                  <Table.Th>{t("orphans.columns.protected")}</Table.Th>
                  <Table.Th>{t("orphans.columns.names")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {report.kinds.map((k) => (
                  <Table.Tr key={k.kind}>
                    <Table.Td>{t(`orphans.kinds.${k.kind as OrphanKind}`)}</Table.Td>
                    <Table.Td>{report.dry_run ? k.total : k.deleted}</Table.Td>
                    <Table.Td>
                      <Group gap={4}>
                        {PROTECT_REASONS.filter((r) => (k.protected[r] ?? 0) > 0).map((r) => (
                          <Badge key={r} size="xs" variant="light" color="gray">
                            {t(`orphans.protect.${r}`)} {k.protected[r]}
                          </Badge>
                        ))}
                      </Group>
                    </Table.Td>
                    <Table.Td style={{ wordBreak: "break-all" }}>
                      {k.items.map((i) => i.name).join("、")}
                      {k.truncated ? ` … ${t("orphans.truncated", { total: k.total })}` : ""}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
            {report.dry_run && found === 0 ? (
              <Text size="xs" c="dimmed">
                {t("orphans.none")}
              </Text>
            ) : null}
          </Stack>
        ) : null}
        <ArchivedList />
      </Stack>
    </Paper>
  );
}
