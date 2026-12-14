import { Badge, Box, Button, Group, SegmentedControl, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  adoptCostarRecordMutation,
  listCostarRecordsOptions,
  listCostarRecordsQueryKey,
  revokeCostarRecordMutation,
  unrevokeCostarRecordMutation,
} from "@/client/@tanstack/react-query.gen";
import type { CostarItem } from "@/client/types.gen";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";

const PAGE_SIZE = 50;
const STATUSES = ["pending", "adopted", "sourceGone", "revoked"] as const;
const STATUS_VALUE = {
  pending: "pending",
  adopted: "adopted",
  sourceGone: "source_gone",
  revoked: "revoked",
} as const;

/** 待审条数 (标签页徽标用). */
export function useCostarPendingCount(): number {
  const { data } = useQuery(
    listCostarRecordsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

/** 共演待审: 名单不空时漏掉的共演里, 只有一个独立来源列了、或身份定不下的, 逐条采纳或驳回. */
export function CostarReviews({ film }: { film?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<(typeof STATUSES)[number]>("pending");
  const [page, setPage] = useState(1);

  const { data, isLoading } = useQuery(
    listCostarRecordsOptions({
      query: {
        status: STATUS_VALUE[status],
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        ...(film != null ? { metadata_id: film } : {}),
      },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

  const options = {
    onSuccess: () => notifications.show({ message: t("costars.done"), color: "teal" }),
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: listCostarRecordsQueryKey(),
      }),
  };
  const adopt = useMutation({ ...adoptCostarRecordMutation(), ...options });
  const revoke = useMutation({ ...revokeCostarRecordMutation(), ...options });
  const unrevoke = useMutation({ ...unrevokeCostarRecordMutation(), ...options });
  const busy = adopt.isPending || revoke.isPending || unrevoke.isPending;

  function actions(item: CostarItem) {
    const path = { record_id: item.id };
    if (item.status === "revoked") {
      return (
        <Button
          size="compact-xs"
          variant="light"
          disabled={busy}
          onClick={() => unrevoke.mutate({ path })}
        >
          {t("costars.actions.unrevoke")}
        </Button>
      );
    }
    return (
      <Group gap={4}>
        {item.status === "pending" && (
          <Button
            size="compact-xs"
            variant="light"
            disabled={busy}
            onClick={() => adopt.mutate({ path })}
          >
            {t("costars.actions.adopt")}
          </Button>
        )}
        <Button
          size="compact-xs"
          variant="default"
          disabled={busy}
          onClick={() => revoke.mutate({ path })}
        >
          {item.status === "pending" ? t("costars.actions.reject") : t("costars.actions.revoke")}
        </Button>
      </Group>
    );
  }

  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("costars.hint")}
      </Text>
      <SegmentedControl
        w="fit-content"
        value={status}
        onChange={(v) => {
          const next = STATUSES.find((s) => s === v);
          if (next == null) return;
          setStatus(next);
          setPage(1);
        }}
        data={STATUSES.map((s) => ({ value: s, label: t(`costars.status.${s}`) }))}
      />
      {items.length === 0 && !isLoading ? (
        <Text c="dimmed" ta="center" py="xl">
          {t("costars.empty")}
        </Text>
      ) : (
        <Box style={{ overflowX: "auto" }}>
          <Table verticalSpacing="sm" highlightOnHover miw={800}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={170}>{t("columns.number")}</Table.Th>
                <Table.Th w={200}>{t("costars.columns.name")}</Table.Th>
                <Table.Th>{t("costars.columns.sources")}</Table.Th>
                <Table.Th w={220}>{t("costars.columns.reason")}</Table.Th>
                <Table.Th w={200}>{t("columns.actions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id} id={`review-costars-${item.id}`}>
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
                    <Text size="sm" fw={600}>
                      {item.name}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Group gap={4}>
                      {(item.sources ?? []).map((s) => (
                        <Badge key={s} variant="light" size="sm" tt="none">
                          {s}
                        </Badge>
                      ))}
                    </Group>
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">
                      {item.reason != null ? t(`costars.reason.${item.reason}`) : "—"}
                    </Text>
                  </Table.Td>
                  <Table.Td>{actions(item)}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Box>
      )}
      <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
    </Stack>
  );
}
