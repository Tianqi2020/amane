import { Badge, Loader, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconTrash } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  deleteForumTrackingMutation,
  forumStatusQueryKey,
  listForumTrackingOptions,
  listForumTrackingQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { ForumTrackingItem } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";
import { useUrlPage } from "@/lib/url-state";

const PAGE_SIZE = 50;

function formatTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

function RowStatus({ item }: { item: ForumTrackingItem }) {
  const { t } = useTranslation("forum");
  if (item.found) return <Badge color="teal">{t("links.tracking.found")}</Badge>;
  if (item.next_search_at == null) return <Badge color="gray">{t("links.tracking.ended")}</Badge>;
  return <Badge color="blue">{t("links.tracking.searching")}</Badge>;
}

export function ForumTrackingTab() {
  const { t } = useTranslation(["forum", "common"]);
  const queryClient = useQueryClient();
  const [page, setPage] = useUrlPage();
  const query = useQuery(
    listForumTrackingOptions({ query: { limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE } }),
  );
  const drop = useMutation({
    ...deleteForumTrackingMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("forum:links.tracking.removed"),
        color: notificationColor("success"),
      });
      void queryClient.invalidateQueries({ queryKey: listForumTrackingQueryKey() });
      void queryClient.invalidateQueries({ queryKey: forumStatusQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const data = query.data;
  return (
    <Stack gap="md">
      {query.isLoading && <Loader size="sm" />}
      {query.error && (
        <Text c="red" size="sm">
          {extractErrorMessage(query.error, t("common:status.error"))}
        </Text>
      )}
      {data && data.items.length === 0 && <EmptyState message={t("forum:links.tracking.empty")} />}
      {data && data.items.length > 0 && (
        <Table.ScrollContainer minWidth={640}>
          <Table highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("forum:links.tracking.number")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.status")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.origin")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.nextSearch")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.lastSearch")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.stopAfter")}</Table.Th>
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {data.items.map((item) => (
                <Table.Tr key={item.number}>
                  <Table.Td>{item.number}</Table.Td>
                  <Table.Td>
                    <Stack gap={2} align="flex-start">
                      <RowStatus item={item} />
                      {item.last_result && (
                        <Text size="xs" c="dimmed">
                          {t(`forum:links.tracking.result.${item.last_result}` as never, {
                            defaultValue: item.last_result,
                          })}
                        </Text>
                      )}
                    </Stack>
                  </Table.Td>
                  <Table.Td>
                    {item.origin === "manual"
                      ? t("forum:links.tracking.originManual")
                      : t("forum:links.tracking.originWanted")}
                  </Table.Td>
                  <Table.Td>
                    {formatTime(item.next_search_at) || t("forum:links.tracking.none")}
                  </Table.Td>
                  <Table.Td>
                    {formatTime(item.last_searched_at) || t("forum:links.tracking.none")}
                  </Table.Td>
                  <Table.Td>
                    {formatTime(item.stop_after) || t("forum:links.tracking.none")}
                  </Table.Td>
                  <Table.Td>
                    <HintedActionIcon
                      variant="subtle"
                      color="red"
                      label={t("forum:links.tracking.remove")}
                      loading={drop.isPending && drop.variables?.path.number === item.number}
                      onClick={() => drop.mutate({ path: { number: item.number } })}
                    >
                      <IconTrash size={16} />
                    </HintedActionIcon>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {data && (
        <ListPagination
          totalPages={Math.max(1, Math.ceil(data.total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
        />
      )}
    </Stack>
  );
}
