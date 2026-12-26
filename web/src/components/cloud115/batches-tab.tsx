import { Badge, Button, Center, Group, Loader, Stack, Table, Text } from "@mantine/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cloud115BatchesOptions, cloud115BatchOptions } from "@/client/@tanstack/react-query.gen";
import type {
  Cloud115BatchItem,
  Cloud115BatchSortField,
  Cloud115OpStatus,
} from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { SortableTh } from "@/components/common/sortable-th";
import { confirm } from "@/lib/confirm";
import { CLOUD115_OP_REASONS } from "@/lib/exhaustive-maps";
import { toneColor, type StatusTone } from "@/lib/ui-colors";
import { useUrlPage, useUrlSort } from "@/lib/url-state";
import { formatTime } from "./format";
import { QueryError } from "@/components/common/query-error";
import { useCloud115Status, useCloud115Tasks } from "./use-cloud115";

const BATCHES_PER_PAGE = 50;
const OPS_PER_PAGE = 50;
const SORT_FIELDS = [
  "time",
  "content",
  "status",
] as const satisfies readonly Cloud115BatchSortField[];

const OP_TONE: Record<Cloud115OpStatus, StatusTone> = {
  pending: "warning",
  done: "success",
  undone: "neutral",
  undo_failed: "danger",
};

export function Cloud115BatchesTab() {
  const { t } = useTranslation("cloud115");
  const status = useCloud115Status();
  const [listPage, setListPage] = useUrlPage();
  const sort = useUrlSort(SORT_FIELDS);
  const query = useQuery({
    ...cloud115BatchesOptions({
      query: {
        sort: sort.sortBy,
        order: sort.order,
        limit: BATCHES_PER_PAGE,
        offset: (listPage - 1) * BATCHES_PER_PAGE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const { undo } = useCloud115Tasks();
  const [opened, setOpened] = useState<Cloud115BatchItem | null>(null);
  // 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = query.error != null && (
    <QueryError error={query.error} onRetry={() => void query.refetch()} />
  );
  if (!query.data)
    return (
      failure || (
        <Center>
          <Loader size="sm" />
        </Center>
      )
    );
  const { items, total } = query.data;
  if (total === 0) return failure || <EmptyState message={t("batches.empty")} />;
  const blocked =
    status.data?.login == null || status.data.scanning || status.data.applying || undo.isPending;
  const askUndo = ({ batch, kinds }: Cloud115BatchItem) => {
    void confirm({
      title: t("batches.undoTitle"),
      // 按这一批做过什么写: 现在设置的归档方式可能已经改过.
      message: t(kinds.copy && !kinds.move ? "batches.undoConfirmCopy" : "batches.undoConfirm"),
      confirmLabel: t("batches.undo"),
      danger: false,
    }).then((ok) => {
      if (ok) undo.mutate({ path: { batch } });
    });
  };
  return (
    <>
      {failure}
      <Table.ScrollContainer minWidth={640}>
        <Table verticalSpacing="xs">
          <Table.Thead>
            <Table.Tr>
              <SortableTh field="time" label={t("batches.time")} {...sort} />
              <SortableTh field="content" label={t("batches.content")} {...sort} />
              <SortableTh field="status" label={t("batches.state")} {...sort} />
              <Table.Th />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((batch) => (
              <Table.Tr key={batch.batch}>
                <Table.Td style={{ whiteSpace: "nowrap" }}>{formatTime(batch.created_at)}</Table.Td>
                <Table.Td>
                  {CLOUD115_OP_REASONS.filter((reason) => (batch.reasons[reason] ?? 0) > 0)
                    .map((reason) =>
                      t("batches.reasonCount", {
                        name: t(`batches.reason.${reason}`),
                        count: batch.reasons[reason] ?? 0,
                      }),
                    )
                    .join(", ")}
                </Table.Td>
                <Table.Td>
                  <Group gap={6} wrap="wrap">
                    {batch.pending > 0 && (
                      <Badge size="sm" variant="light" color={toneColor("warning")}>
                        {t("batches.pending", { count: batch.pending })}
                      </Badge>
                    )}
                    {batch.done > 0 && (
                      <Badge size="sm" variant="light" color={toneColor("success")}>
                        {t("batches.done", { count: batch.done })}
                      </Badge>
                    )}
                    {batch.undone > 0 && (
                      <Badge size="sm" variant="light" color={toneColor("neutral")}>
                        {t("batches.undone", { count: batch.undone })}
                      </Badge>
                    )}
                    {batch.undo_failed > 0 && (
                      <Badge size="sm" variant="light" color={toneColor("danger")}>
                        {t("batches.undoFailed", { count: batch.undo_failed })}
                      </Badge>
                    )}
                  </Group>
                </Table.Td>
                <Table.Td>
                  <Group gap="xs" wrap="nowrap" justify="flex-end">
                    <Button
                      size="compact-xs"
                      variant="light"
                      style={{ flexShrink: 0 }}
                      onClick={() => setOpened(batch)}
                    >
                      {t("batches.details")}
                    </Button>
                    {batch.done + batch.undo_failed + batch.pending > 0 && (
                      <Button
                        size="compact-xs"
                        variant="light"
                        color={toneColor("warning")}
                        style={{ flexShrink: 0 }}
                        disabled={blocked}
                        onClick={() => askUndo(batch)}
                      >
                        {t("batches.undo")}
                      </Button>
                    )}
                  </Group>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      <ListPagination
        totalPages={Math.max(1, Math.ceil(total / BATCHES_PER_PAGE))}
        page={listPage}
        onChange={setListPage}
      />
      {opened !== null && (
        <BatchDetails key={opened.batch} batch={opened} onClose={() => setOpened(null)} />
      )}
    </>
  );
}

function BatchDetails({ batch, onClose }: { batch: Cloud115BatchItem; onClose: () => void }) {
  const { t } = useTranslation("cloud115");
  const query = useQuery(cloud115BatchOptions({ path: { batch: batch.batch } }));
  const [page, setPage] = useState(1);
  const ops = query.data?.ops ?? [];
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("batches.detailsTitle", { time: formatTime(batch.created_at) })}
      cancelLabel={t("batches.close")}
    >
      {query.error && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.data && ops.length === 0 && <EmptyState message={t("batches.noSteps")} />}
      {ops.length > 0 && (
        <Stack gap="sm">
          <Table.ScrollContainer minWidth={560}>
            <Table verticalSpacing={4}>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("batches.step")}</Table.Th>
                  <Table.Th>{t("batches.path")}</Table.Th>
                  <Table.Th>{t("batches.state")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {ops.slice((page - 1) * OPS_PER_PAGE, page * OPS_PER_PAGE).map((op) => (
                  <Table.Tr key={op.id}>
                    <Table.Td style={{ whiteSpace: "nowrap" }}>
                      {t(`batches.kind.${op.kind}`)}
                    </Table.Td>
                    <Table.Td>
                      {[op.path_before, op.path_after]
                        .filter((path) => path != null)
                        .map((path) => (
                          <Text key={path} size="xs" style={{ overflowWrap: "anywhere" }}>
                            {path}
                          </Text>
                        ))}
                    </Table.Td>
                    <Table.Td>
                      <Badge size="sm" variant="light" color={toneColor(OP_TONE[op.status])}>
                        {t(`batches.status.${op.status}`)}
                      </Badge>
                      {op.error != null && op.error !== "" && (
                        <Text size="xs" c={toneColor("danger")}>
                          {op.error}
                        </Text>
                      )}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
          <ListPagination
            totalPages={Math.max(1, Math.ceil(ops.length / OPS_PER_PAGE))}
            page={page}
            onChange={setPage}
          />
        </Stack>
      )}
    </FormModal>
  );
}
