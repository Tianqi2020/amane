import { Badge, Box, Button, Group, SegmentedControl, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getMetadataOptions,
  getMetadataQueryKey,
  listSeriesFolderReviewsOptions,
  listSeriesFolderReviewsQueryKey,
  resolveSeriesFolderReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  SeriesFolderAction,
  SeriesFolderResolution,
  SeriesFolderReviewItem,
  SeriesFolderReviewStatus,
} from "@/client/types.gen";
import { ListPagination } from "@/components/common/list-pagination";
import { MergeDialog } from "@/components/metadata/merge-dialog";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";

const PAGE_SIZE = 50;
const STATUSES = ["pending", "resolved"] as const satisfies readonly SeriesFolderReviewStatus[];

const STATUS_I18N_KEY = exhaustiveRecord<SeriesFolderReviewStatus>()({
  pending: "series.status.pending",
  resolved: "series.status.resolved",
} as const satisfies Record<SeriesFolderReviewStatus, ParseKeys<"nfoReviews">>);

const RESOLUTION_I18N_KEY = exhaustiveRecord<SeriesFolderResolution>()({
  source_changed: "series.resolution.source_changed",
  keep_folder: "series.resolution.keep_folder",
  accept_new: "series.resolution.accept_new",
} as const satisfies Record<SeriesFolderResolution, ParseKeys<"nfoReviews">>);

const DASH = "—";

/** 系列文件夹审核: 整理时因系列与文件夹不一致而被拦下的文件. */
export function SeriesFolderReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<SeriesFolderReviewStatus>("pending");
  const [page, setPage] = useState(1);
  /** 正在换源的待确认项; 非空时取其完整元数据并打开对比框. */
  const [mergeTarget, setMergeTarget] = useState<SeriesFolderReviewItem | null>(null);

  const { data, isLoading } = useQuery(
    listSeriesFolderReviewsOptions({
      query: { status, offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

  const metadataQuery = useQuery({
    ...getMetadataOptions({ path: { metadata_id: mergeTarget?.metadata_id ?? 0 } }),
    enabled: mergeTarget != null,
  });

  const resolve = useMutation({
    ...resolveSeriesFolderReviewMutation(),
    onSuccess: (res, vars) => {
      notifications.show({
        message: vars.body.action === "recheck" ? t("series.rechecked") : t("series.released"),
        color: "teal",
      });
      if (res.organize_task_ids.length > 0) {
        notifications.show({
          message: t("organizeQueued", { num: res.organize_task_ids.length }),
          color: "blue",
        });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    // 409 时后台也可能刷新了拦下时的快照, 成败都重取列表.
    onSettled: () => queryClient.invalidateQueries({ queryKey: listSeriesFolderReviewsQueryKey() }),
  });

  function decide(item: SeriesFolderReviewItem, action: SeriesFolderAction) {
    resolve.mutate({ path: { review_id: item.id }, body: { action } });
  }

  async function acceptNew(item: SeriesFolderReviewItem) {
    if (item.series == null) return;
    const ok = await confirm({
      message: t("series.confirmAccept", { series: item.series }),
      danger: false,
    });
    if (ok) decide(item, "accept_new");
  }

  const merging = mergeTarget != null ? metadataQuery.data?.metadata : undefined;

  return (
    <Stack gap="md">
      <SegmentedControl
        w="fit-content"
        value={status}
        onChange={(v) => {
          const next = STATUSES.find((s) => s === v);
          if (next == null) return;
          setStatus(next);
          setPage(1);
        }}
        data={STATUSES.map((s) => ({ value: s, label: t(STATUS_I18N_KEY[s]) }))}
      />
      {items.length === 0 && !isLoading ? (
        <Text c="dimmed" ta="center" py="xl">
          {t("series.empty")}
        </Text>
      ) : (
        <Box style={{ overflowX: "auto" }}>
          <Table verticalSpacing="sm" highlightOnHover miw={900}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={170}>{t("columns.number")}</Table.Th>
                <Table.Th w={260}>{t("series.columns.folder")}</Table.Th>
                <Table.Th>{t("series.columns.sources")}</Table.Th>
                <Table.Th w={status === "pending" ? 260 : 160}>{t("columns.actions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <Link
                      to="/meta/$metadataId"
                      params={{ metadataId: String(item.metadata_id) }}
                      style={{
                        color: "var(--mantine-color-anchor)",
                        fontWeight: 600,
                        fontSize: "var(--mantine-font-size-sm)",
                      }}
                    >
                      {item.number}
                    </Link>
                    {item.title != null && (
                      <Text size="xs" c="dimmed" lineClamp={2}>
                        {item.title}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm" style={{ wordBreak: "break-word" }}>
                      {item.folder_name} → {item.series ?? DASH}
                    </Text>
                    <Text size="xs" c="dimmed">
                      {t("series.studioPublisher", {
                        studio: item.studio ?? DASH,
                        publisher: item.publisher ?? DASH,
                      })}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <SourcesTable item={item} />
                  </Table.Td>
                  <Table.Td>
                    {item.status === "pending" ? (
                      <Group gap={4}>
                        <Button
                          size="compact-xs"
                          variant="light"
                          disabled={resolve.isPending}
                          onClick={() => setMergeTarget(item)}
                        >
                          {t("series.actions.changeSource")}
                        </Button>
                        <Button
                          size="compact-xs"
                          variant="light"
                          disabled={resolve.isPending}
                          onClick={() => decide(item, "keep_folder")}
                        >
                          {t("series.actions.keepFolder")}
                        </Button>
                        <Button
                          size="compact-xs"
                          variant="light"
                          disabled={resolve.isPending || item.series == null}
                          onClick={() => void acceptNew(item)}
                        >
                          {t("series.actions.acceptNew")}
                        </Button>
                      </Group>
                    ) : (
                      item.resolution != null && (
                        <Badge size="sm" variant="light">
                          {t(RESOLUTION_I18N_KEY[item.resolution])}
                        </Badge>
                      )
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Box>
      )}
      <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
      {merging != null && (
        <MergeDialog
          metadata={merging}
          opened
          onClose={() => setMergeTarget(null)}
          onMerged={() => {
            void queryClient.invalidateQueries({
              queryKey: getMetadataQueryKey({ path: { metadata_id: merging.id } }),
            });
            if (mergeTarget != null) decide(mergeTarget, "recheck");
          }}
        />
      )}
    </Stack>
  );
}

/** 各来源的系列 / 片商 / 标题; 系列与拦下时的系列不同的标橙色. */
function SourcesTable({ item }: { item: SeriesFolderReviewItem }) {
  const { t } = useTranslation("nfoReviews");
  const rows = Object.entries(item.sources);
  if (rows.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        {DASH}
      </Text>
    );
  }
  return (
    <Table withRowBorders={false} verticalSpacing={2} horizontalSpacing="xs">
      <Table.Thead>
        <Table.Tr>
          <Table.Th>{t("series.columns.source")}</Table.Th>
          <Table.Th>{t("fields.series")}</Table.Th>
          <Table.Th>{t("fields.studio")}</Table.Th>
          <Table.Th>{t("fields.title")}</Table.Th>
        </Table.Tr>
      </Table.Thead>
      <Table.Tbody>
        {rows.map(([site, info]) => (
          <Table.Tr key={site}>
            <Table.Td>
              <Text size="xs">{site}</Text>
            </Table.Td>
            <Table.Td>
              <Text size="xs" c={info.series !== item.series ? "orange" : undefined}>
                {info.series ?? DASH}
              </Text>
            </Table.Td>
            <Table.Td>
              <Text size="xs">{info.studio ?? DASH}</Text>
            </Table.Td>
            <Table.Td>
              <Text size="xs" lineClamp={1}>
                {info.title ?? DASH}
              </Text>
            </Table.Td>
          </Table.Tr>
        ))}
      </Table.Tbody>
    </Table>
  );
}
