import { Anchor, Badge, Button, Group, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  getMetadataOptions,
  getMetadataQueryKey,
  listSeriesFolderReviewsOptions,
  listSeriesFolderReviewsQueryKey,
  resolveSeriesFolderReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  MetadataResponse,
  SeriesFolderAction,
  SeriesFolderResolution,
  SeriesFolderReviewItem,
  SeriesFolderReviewSortField,
  SeriesFolderReviewStatus,
} from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { SortableTh } from "@/components/common/sortable-th";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { MergeDialog } from "@/components/metadata/merge-dialog";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { invalidateTaskGroupQueries } from "@/lib/connection";
import { tabView } from "@/lib/last-view";
import { toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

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

/** 与后端 folder_name_for 同口径: 系列, 制作商, 发行商里第一个非空值. */
function folderNameFor(item: SeriesFolderReviewItem): string | null {
  for (const value of [item.series, item.studio, item.publisher]) {
    const trimmed = value?.trim();
    if (trimmed) return trimmed;
  }
  return null;
}

const SORT_FIELDS = ["number", "folder"] as const satisfies readonly SeriesFolderReviewSortField[];

/** 待审标签上的待审数量. */
export function useSeriesFolderPendingCount(): number {
  const { data } = useQuery(
    listSeriesFolderReviewsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

/** 系列文件夹审核: 整理时因系列与文件夹不一致而被拦下的文件. */
export function SeriesFolderReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useUrlEnum("status", STATUSES, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);
  /** 正在换源的待确认项与它的完整元数据; 非空时打开对比框. */
  const [mergeTarget, setMergeTarget] = useState<{
    item: SeriesFolderReviewItem;
    metadata: MetadataResponse;
  } | null>(null);
  /** 正在取元数据的待确认项. */
  const [loadingId, setLoadingId] = useState<number | null>(null);

  const { data, isPending, error, refetch } = useQuery(
    listSeriesFolderReviewsOptions({
      query: { status, offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE, sort: sortBy, order },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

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
      if (res.organize_manual) {
        notifications.show({ message: t("organizeManual"), color: "yellow" });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    // 409 时后台也可能刷新了拦下时的快照, 成败都重取列表.
    onSettled: () => {
      invalidateTaskGroupQueries(queryClient);
      return queryClient.invalidateQueries({ queryKey: listSeriesFolderReviewsQueryKey() });
    },
  });

  function decide(item: SeriesFolderReviewItem, action: SeriesFolderAction, expected?: string) {
    resolve.mutate({ path: { review_id: item.id }, body: { action, expected } });
  }

  async function acceptNew(item: SeriesFolderReviewItem) {
    const name = folderNameFor(item);
    if (name == null) return;
    const ok = await confirm({
      message: t("series.confirmAccept", { name }),
      danger: false,
    });
    if (ok) decide(item, "accept_new", name);
  }

  async function changeSource(item: SeriesFolderReviewItem) {
    setLoadingId(item.id);
    try {
      const res = await queryClient.fetchQuery({
        ...getMetadataOptions({ path: { metadata_id: item.metadata_id } }),
        staleTime: 0,
      });
      setMergeTarget({ item, metadata: res.metadata });
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
    } finally {
      setLoadingId(null);
    }
  }

  return (
    <>
      <ReviewTabLayout
        toggle={
          <EnumToggle
            options={STATUSES}
            value={status}
            getLabel={(s) => t(STATUS_I18N_KEY[s])}
            onChange={(next) => {
              setStatus(next);
            }}
          />
        }
        count={data?.total}
        toolbar={status === "pending" ? <RejudgeButton kind="series_folder" /> : undefined}
        loading={isPending}
        error={error}
        onRetry={() => void refetch()}
        empty={items.length === 0}
        emptyMessage={t(status === "pending" ? "series.empty" : "series.emptyResolved")}
        emptyAction={
          status === "pending" && (
            <>
              <Text size="sm" c="dimmed" ta="center" maw={560}>
                {t("series.onlyBlocked")}
              </Text>
              <Link
                to="/nfo-reviews"
                search={{ ...tabView("/nfo-reviews", "unresolved"), tab: "unresolved" }}
              >
                <Anchor component="span" size="sm">
                  {t("series.toUnresolved")}
                </Anchor>
              </Link>
            </>
          )
        }
        page={page}
        totalPages={totalPages}
        onPageChange={setPage}
      >
        <Table.ScrollContainer minWidth={900} type="native">
          <Table verticalSpacing="sm" highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <SortableTh
                  field="number"
                  label={t("columns.number")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                  w={170}
                />
                <SortableTh
                  field="folder"
                  label={t("series.columns.folder")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                  w={260}
                />
                <Table.Th>{t("series.columns.sources")}</Table.Th>
                <Table.Th w={status === "pending" ? 260 : 160}>{t("columns.actions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    <OriginLink
                      kind="meta"
                      id={item.metadata_id}
                      style={{
                        color: "var(--mantine-color-anchor)",
                        fontWeight: 600,
                        fontSize: "var(--mantine-font-size-sm)",
                      }}
                    >
                      {item.number}
                    </OriginLink>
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
                      <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
                        <Button
                          size="compact-xs"
                          variant="light"
                          loading={loadingId === item.id}
                          disabled={resolve.isPending || loadingId != null}
                          onClick={() => void changeSource(item)}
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
                          disabled={resolve.isPending || folderNameFor(item) == null}
                          onClick={() => void acceptNew(item)}
                        >
                          {t("series.actions.acceptNew")}
                        </Button>
                      </Group>
                    ) : (
                      item.resolution != null && (
                        <Stack gap={2} align="flex-start">
                          <Badge size="sm" variant="light">
                            {t(RESOLUTION_I18N_KEY[item.resolution])}
                          </Badge>
                          {item.resolution === "source_changed" && (
                            <RejudgeNote kind="series_folder" rowId={item.id} />
                          )}
                        </Stack>
                      )
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </ReviewTabLayout>
      {mergeTarget != null && (
        <MergeDialog
          metadata={mergeTarget.metadata}
          opened
          onClose={() => setMergeTarget(null)}
          onMerged={() => {
            void queryClient.invalidateQueries({
              queryKey: getMetadataQueryKey({ path: { metadata_id: mergeTarget.metadata.id } }),
            });
            decide(mergeTarget.item, "recheck");
          }}
        />
      )}
    </>
  );
}

/** 各来源的系列 / 制作商 / 标题; 系列与拦下时的系列不同的标黄色. */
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
              <Text size="xs" c={info.series !== item.series ? toneColor("warning") : undefined}>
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
